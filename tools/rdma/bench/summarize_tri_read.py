#!/usr/bin/env python3
"""Recompute the 4 paired blocks of HERMIT-TRI-20261215-1552-R2 offline."""
import argparse
import csv
import json
import re
from pathlib import Path
from statistics import median

from tri_read import SETTINGS, count, delta, mappings, plan, require

BLOCKS = range(1, 5)
METRICS = ("p50_us", "p99_us", "scan_ms")


def check_connections(root):
    client, server = root/"host61", root/"host58"
    for block in BLOCKS:
        for d in (1, 8):
            prefix = f"b{block}-d{d}."
            # The dmesg ring wrapped on b4-d8. Match the last pre-load lines.
            old = (client/(prefix+"before")).read_text().splitlines()
            new = (client/(prefix+"connected")).read_text().splitlines()
            require(len(old) >= 20 and new.count(old[-1]) == 1, prefix)
            start = new.index(old[-1]) + 1
            require(new[start-20:start] == old[-20:], prefix)
            logs = [("\n".join(new[start:]), f"requested={d} sent={d} actual={d}"),
                    ((server/(prefix+"log")).read_text(), f"limit={d} responder={d}")]
            for log, fields in logs:
                ids = re.findall(r"rswap: qp=(\d+) read_depth " + fields + r"\b", log)
                require(sorted(map(int, ids)) == list(range(192)), (prefix, fields))
            def peers(host):
                log = (host/(prefix+"qp")).read_text()
                return set(re.findall(r"lqpn (\d+) rqpn (\d+) type RC state RTS", log))
            ids = peers(client)
            require(len(ids) == 192 and ids == {(b, a) for a, b in peers(server)}, prefix)
            for suffix in ("insmod", "rc"):
                require(int((client/(prefix+suffix)).read_text()) == 0, (prefix, suffix))


def errors(snapshot):
    return [line.split()[-1] for line in snapshot["order_stats"].splitlines()[1:]]


def read_run(folder, spec, depth):
    row = json.loads((folder/"raw.json").read_text())
    layout, local, wr = spec
    require((row["layout"], row["local"], row["wr"], row["depth"]) == (*spec, depth), folder)
    for name in ("coalesce_stride_min_run", "coalesce_stride_max_gap"):
        require(int(row["knobs"][name]) == SETTINGS[name], (folder, name))
    for name, value in (("read_depth", depth), ("swapin_max_order", local),
                        ("read_wr_order", wr), ("effective_order_mask", 0x15),
                        ("va_reserve_mode", int(layout == "indexed"))):
        require(int(row["knobs"][name], 0) == value, (folder, name))
    require("swapped=8192/8192" in (folder/"stderr").read_text(), folder)
    times = sorted(row["window_ns"])
    require(row["checksum"] == 13056277189696331776 and len(times) == 512 and
            times[0] > 0 and sum(times) <= row["elapsed_ns"], folder)
    require((times[255], times[506]) == (row["p50_ns"], row["p99_ns"]), folder)
    before, swapped, scanned = (row[k] for k in ("before", "SWAPPED", "SCANNED"))
    for event in (swapped, scanned):
        require(event["stat"].split()[6] == before["stat"].split()[6], folder)
        require(errors(before) and errors(event) == errors(before), folder)
    for key, a, b in (("write", before, swapped), ("read", swapped, scanned)):
        hist = delta(a, b)
        require(hist == row[key], (folder, key))
        pages = 0
        for label, n in hist.items():
            size = int(label.split("_")[-1])
            require(n > 0 and label.startswith(key + "_") and
                    (key != "read" or size <= 1 << wr), (folder, label))
            pages += size * n
        require(pages == 8192, (folder, key, pages))
    mapped = mappings(swapped, scanned, local)
    require(mapped == row["mapped"], folder)
    handed = (count(swapped, "va_reserve_stats", "pages_handed") -
              count(before, "va_reserve_stats", "pages_handed"))
    require(handed == row["reserved_pages_used"], folder)
    expected = {"write_direct_16": 512} if layout == "extent" else {"write_direct_1": 8192}
    coalesced = sum(n for k, n in mapped.items() if k.startswith("coalesced_"))
    rest = sorted(row["window_ns"][1:])
    return dict(layout=layout, local_KiB=4 << local, wr_cap_KiB=4 << wr, depth=depth,
                p50_us=times[255]/1000, p99_us=times[506]/1000, scan_ms=row["elapsed_ns"]/1e6,
                p50_after_first_us=rest[255]/1000, p99_after_first_us=rest[505]/1000,
                read_wrs=sum(row["read"].values()), coalesced=coalesced, handed=handed,
                layout_ok=row["write"] == expected and handed == (8192 if layout == "indexed" else 0),
                read_hist=json.dumps(row["read"], sort_keys=True),
                mapped_hist=json.dumps(mapped, sort_keys=True))


def collect(root):
    runs = {}
    expected = {s for _, _, s in plan(0, 1)}
    for block in BLOCKS:
        first = None
        for depth in (1, 8):
            group = root/f"b{block}-d{depth}"
            jobs = json.loads((group/"plan.json").read_text())
            require(len(jobs) == len(list(group.glob("*/raw.json"))) == 11, group)
            require({tuple(s) for _, _, s in jobs} == expected, group)
            require(first is None or first == jobs, group)
            first = jobs
            for idx, (rep, pos, cell) in enumerate(jobs):
                require(rep == 0 and idx == pos, (group, idx))
                spec = tuple(cell)
                row = read_run(group/f"r{rep}-{idx:02d}", spec, depth)
                runs[block, depth, spec] = dict(block=block, position=idx, **row)
    return runs


def compare(runs):
    for spec in sorted({s for _, _, s in runs}):
        pairs = [(runs[b, 1, spec], runs[b, 8, spec]) for b in BLOCKS]
        result = {k: pairs[0][0][k] for k in ("layout", "local_KiB", "wr_cap_KiB")}
        result["layout_ok_pairs"] = sum(a["layout_ok"] and b["layout_ok"] for a, b in pairs)
        for key in ("read_hist", "mapped_hist"):
            result[key + "_equal_pairs"] = sum(a[key] == b[key] for a, b in pairs)
        for key in (*METRICS, "p50_after_first_us", "p99_after_first_us", "read_wrs", "coalesced"):
            for i, depth in enumerate((1, 8)):
                result[f"d{depth}_{key}"] = round(median(p[i][key] for p in pairs), 6)
            if key in METRICS:
                gains = [100 * (1 - b[key]/a[key]) for a, b in pairs]
                result[key + "_reduction_pct"] = round(median(gains), 3)
                result[key + "_d8_faster_pairs"] = sum(x > 0 for x in gains)
        yield result


def contrasts(runs):
    """Compare layouts, local folios and WR caps on the very same QP connection."""
    for d in (1, 8):
        for a, b in [
            (("indexed", 4, w), ("stripes", 4, w)) for w in (0, 4)
        ] + [
            (("extent", 4, 0), ("extent", 0, 0)),
            (("extent", 4, 4), ("extent", 4, 0)),
            (("extent", 4, 4), ("extent", 4, 2)),
            (("extent", 4, 4), ("indexed", 4, 4)),
            (("extent", 2, 0), ("extent", 2, 4)),
        ]:
            def label(spec):
                layout, local, wr = spec
                return f"{layout}-{4 << local}-{4 << wr}"

            for metric in METRICS:
                x = [runs[i, d, a][metric] for i in BLOCKS]
                y = [runs[i, d, b][metric] for i in BLOCKS]
                gains = [100 * (1 - u / v) for u, v in zip(x, y)]
                yield dict(depth=d, candidate=label(a), reference=label(b), metric=metric,
                           median_reduction_pct=round(median(gains), 4),
                           faster_pairs=sum(v > 0 for v in gains),
                           **{f"b{i}_pct": round(v, 4) for i, v in zip(BLOCKS, gains)})


def write(path, rows):
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, list(rows[0]), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="directory containing b1-d1 … b4-d8")
    parser.add_argument("out", type=Path)
    parser.add_argument("--logs", type=Path, help="Tester folder containing host58 and host61")
    args = parser.parse_args()
    if args.logs:
        check_connections(args.logs)
        print("Verified 8 connections x 192 QP pairs.")
    data = collect(args.root)
    paired = list(compare(data))
    args.out.mkdir(exist_ok=True, parents=True)
    write(args.out/"runs.csv", list(data.values()))
    write(args.out/"paired.csv", paired)
    write(args.out/"contrasts.csv", list(contrasts(data)))
    print(f"{len(data)} runs, {len(paired)} comparisons.")
    if not args.logs:
        print("Actual QP depths unchecked. Supply --logs to verify.")
