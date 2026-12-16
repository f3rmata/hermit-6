#!/usr/bin/env python3
"""Measure one already connected, exclusive Hermit test host. See --plan."""
import argparse
import json
import os
from pathlib import Path
import random
import select
import subprocess
import time

H = Path("/sys/kernel/debug/hermit")
M = Path("/sys/module/rswap_client/parameters")
T = Path("/sys/kernel/mm/transparent_hugepage")
VA = ["va_reserve_mode", "va_reserve_window_order", "va_reserve_ms", "va_reserve_pages"]
# The first 16 faults in a striped mapping occupy one 64 KiB window.
# Starting on page 2 mixes fresh resident pages with swap entries and can
# discard already issued READs when install() detects an extra reference.
WINDOW_PAGES = 16
SETTINGS = dict(remote_order_mask="0x15", bypass_swapcache="Y", coalesce_mode=1,
                coalesce_max_order=4, coalesce_stride_min_run=WINDOW_PAGES + 1,
                coalesce_stride_max_gap=WINDOW_PAGES,
                targeted_collapse_mode=0, joint_ctl_enable=0, joint_cold_ro_swapcache=0,
                retain_mthp_swapcache="N", mthp_age_split_enable=0, mthp_split_enable=0,
                mthp_pebs_enable=0, mthp_collapse_orders=0, batch_swapout="N",
                reserve_gate_pages=0, speculative_io="N", lazy_poll="N", apt_reclaim="N")
FILES = [M/"wr_stats", H/"swapin_order_stats", H/"order_stats", H/"coalesce_stats",
         H/"va_reserve_stats", H/"retain_mthp_stats", Path("/sys/class/block/sdb6/stat")]


def require(ok, detail):
    if not ok:
        raise RuntimeError(detail)


def get(path):
    text = path.read_text().strip()
    return text.split("[")[1].split("]")[0] if "[" in text else text


def put(path, value):
    path.write_text(str(value) + "\n")
    actual = get(path)
    if actual != str(value):
        require(int(actual, 0) == int(str(value), 0), (path, value, actual))


def va(mode, order, ms, pages):
    put(H/VA[-1], 0)
    put(H/VA[0], 0)
    for name, val in zip(VA[1:3], (order, ms)):
        put(H/name, val)
    put(H/VA[0], mode)
    put(H/VA[-1], pages)


def snapshot():
    return {p.name: p.read_text() for p in FILES}


def stats(s):
    wr = {}
    batch = False
    for line in s["wr_stats"].splitlines():
        k, w, r, wb, rb = line.split()
        if k in ("order", "pages"):
            batch = k == "pages"
            continue
        size = int(k) if batch else 1 << int(k)
        for key, val in (("write", w), ("read", r)):
            label = f"{key}_{'batch' if batch else 'direct'}_{size}"
            wr[label] = int(val)
    return wr


def delta(a, b):
    x, y = stats(a), stats(b)
    return {k: y[k] - v for k, v in x.items() if y[k] != v}


def count(snapshot, name, key):
    return int(dict(line.split() for line in snapshot[name].splitlines())[key])


def mappings(before, after, cap):
    def parse(s):
        header, *lines = s["swapin_order_stats"].splitlines()
        require(header.split() == ["order", "direct", "coalesced", "swapcache"], header)
        return {(int(order), path): int(value) for order, *vals in map(str.split, lines)
                for path, value in zip(header.split()[1:], vals)}

    x, y = parse(before), parse(after)
    diff = {}
    for (order, path), v in x.items():
        n = y[order, path] - v
        require(n >= 0 and (not n or path == "swapcache" or order <= cap),
                (order, path, n, cap))
        if n:
            diff[f"{path}_{1 << order}"] = n
    require(diff, "no remote mappings")
    return diff


def measure(args, spec, output):
    layout, local, wr = spec
    indexed = layout == "indexed"
    va(int(indexed), 4, 5000, 16 if indexed else 0)
    put(H/"swapin_max_order", local)
    put(M/"read_wr_order", wr)
    knobs = {p.name: get(p) for p in [M/"read_wr_order", M/"read_depth",
             H/"swapin_max_order", H/"effective_order_mask", H/"coalesce_stride_min_run",
             H/"coalesce_stride_max_gap", *(H/name for name in VA)]}
    row = dict(depth=args.depth, layout=layout, local=local, wr=wr, before=snapshot(),
               knobs=knobs)
    output.mkdir()
    with (output/"stderr").open("w") as log:
        child = subprocess.Popen([str(args.binary.resolve()),
                                  "extent" if layout == "extent" else "stripes"],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=log, text=True)
        try:
            for event in ("SWAPPED", "SCANNED"):
                require(select.select([child.stdout], [], [], 120)[0], ("timeout", event))
                require(child.stdout.readline().strip() == event, (output, event))
                row[event] = snapshot()
                child.stdin.write("\n")
                child.stdin.flush()
            result, _ = child.communicate(timeout=30)
            require(child.returncode == 0, (output, child.returncode))
            row.update(json.loads(result))
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
            (output/"raw.json").write_text(json.dumps(row) + "\n")
    require(row["checksum"] == 13056277189696331776 and len(row["window_ns"]) == 512, output)
    for name, a, b in (("write", "before", "SWAPPED"), ("read", "SWAPPED", "SCANNED")):
        diff = delta(row[a], row[b])
        row[name] = diff
        require(all(k.startswith(name + "_") and v > 0 for k, v in diff.items()), diff)
        require(sum(int(k.split("_")[-1]) * v for k, v in diff.items()) == 8192, diff)
        if name == "read":
            require(all(int(k.split("_")[-1]) <= 1 << wr for k in diff), diff)
    require(row["before"]["stat"].split()[6] == row["SCANNED"]["stat"].split()[6], output)
    row["mapped"] = mappings(row["SWAPPED"], row["SCANNED"], local)
    row["reserved_pages_used"] = (count(row["SWAPPED"], "va_reserve_stats", "pages_handed")
                                  - count(row["before"], "va_reserve_stats", "pages_handed"))
    row["layout_matched"] = (row["write"] == {"write_direct_16": 512} if layout == "extent"
                             else row["write"] == {"write_direct_1": 8192}
                             and row["reserved_pages_used"] == (8192 if indexed else 0))
    for event in ("SWAPPED", "SCANNED"):
        def errors(s):
            return sum(int(line.split()[-1]) for line in s["order_stats"].splitlines()[1:])
        require(errors(row[event]) == errors(row["before"]), event)
    row["p50_ns"] = sorted(row["window_ns"])[255]
    row["p99_ns"] = sorted(row["window_ns"])[506]
    (output/"raw.json").write_text(json.dumps(row) + "\n")
    print(output.name, spec, row["layout_matched"], row["mapped"], row["read"], row["p50_ns"],
          row["p99_ns"], flush=True)


def plan(seed, repeats):
    cells = [("extent", local, wr) for local, wr in
             ((0, 4), (2, 4), (4, 4), (4, 2), (4, 0), (0, 0), (2, 0))]
    cells.extend((layout, 4, wr) for layout in ("stripes", "indexed") for wr in (0, 4))
    rng = random.Random(seed)
    for r in range(repeats):
        for i, cell in enumerate(rng.sample(cells, len(cells))):
            yield r, i, cell


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--depth", type=int, choices=[1, 8], required=True)
    ap.add_argument("--repeats", type=int, default=5)
    ap.add_argument("--seed", type=int, default=20261215)
    ap.add_argument("--binary", type=Path, default=Path("./tri_read"))
    ap.add_argument("--out", type=Path)
    ap.add_argument("--plan", action="store_true")
    args = ap.parse_args()
    jobs = list(plan(args.seed, args.repeats))
    require(jobs, "positive repeats required")
    if args.plan:
        print(json.dumps(jobs))
        return
    require(args.out and args.binary.is_file(), "need binary and fresh --out")
    require(os.geteuid() == 0 and len(os.sched_getaffinity(0)) == 1, "pin as root")
    require(Path("/proc/self/cgroup").read_text().strip().startswith("0::/hermit-tri-"),
            "run in private hermit-tri-* memory cgroup")
    swaps = Path("/proc/swaps").read_text().splitlines()[1:]
    require(len(swaps) == 1 and swaps[0].split()[0] == "/dev/sdb6", "need sdb6 only")
    require(int(get(M/"read_depth")) == args.depth, "wrong requested depth")
    controls = {H/name: val for name, val in SETTINGS.items()}
    controls[T/"enabled"] = "never"
    for p in sorted(T.glob("hugepages-*kB/enabled")):
        controls[p] = "madvise" if p.parent.name in ("hugepages-16kB", "hugepages-64kB") else "never"
    old = {p: get(p) for p in [*controls, H/"swapin_max_order", M/"read_wr_order"]}
    old_va = [get(H/name) for name in VA]
    args.out.mkdir()
    (args.out/"plan.json").write_text(json.dumps(jobs))
    original = {str(p): v for p, v in old.items()}
    original.update(zip(VA, old_va))
    (args.out/"original.json").write_text(json.dumps(original))
    try:
        for p, v in controls.items():
            put(p, v)
        require(int(get(H/"effective_order_mask"), 0) == 0x15, "order mask")
        for rep, index, spec in jobs:
            measure(args, spec, args.out/f"r{rep}-{index:02d}")
    finally:
        bad = []
        try:
            va(*old_va)
        except Exception as exc:
            bad.append(str(exc))
        for p, v in reversed(list(old.items())):
            try:
                put(p, v)
            except Exception as exc:
                bad.append(str(exc))
        require(not bad, bad)
        time.sleep(0.2)
        (args.out/"final.json").write_text(json.dumps(snapshot()))


if __name__ == "__main__":
    main()
