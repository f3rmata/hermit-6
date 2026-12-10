#!/usr/bin/env python3
"""Runner for Killer Experiments K1 (Scan->Point->Scan vs O1/plan2/O4) and K2 (Concurrent Scan+Point)."""
import argparse
import csv
import json
import os
from pathlib import Path
import pwd
import random
import re
import signal
import subprocess
import time

D = Path('/sys/kernel/debug/hermit')
T = Path('/sys/kernel/mm/transparent_hugepage')
WR = Path('/sys/module/rswap_client/parameters/wr_stats')
CG = Path('/sys/fs/cgroup')
PC = Path('/proc/sys/vm/page-cluster')
SDB6 = Path('/sys/class/block/sdb6/stat')

# (joint_ctl, anon_cap, pebs, split, age_split, collapse, recheck, cold_ro, bypass, pc)
K12_POLICIES = {
    'static':       (0, 0, 0, 0, 0, 0, 0, 0, 'Y', 3),
    'hermit-sc':    (0, 0, 0, 0, 0, 0, 0, 0, 'N', 0),
    'plan2':        (1, 0, 0, 0, 0, 0, 0, 0, 'Y', 3),
    'plan2-ac':     (1, 1, 0, 0, 0, 0, 0, 0, 'Y', 3),
    'plan2-coldro': (1, 1, 0, 0, 0, 0, 0, 1, 'Y', 3),
    'split-only':   (1, 1, 1, 1, 1, 0, 0, 0, 'Y', 3),
    'split-coldro': (1, 1, 1, 1, 1, 0, 0, 1, 'Y', 3),
    'full-all':     (1, 1, 1, 1, 1, 1, 1, 0, 'Y', 3),
    'o4-4k':        (0, 0, 0, 0, 0, 0, 0, 0, 'Y', 3),
    'o4-16k':       (0, 0, 0, 0, 0, 0, 0, 0, 'Y', 3),
}


def put(path, value):
    path.write_text(str(value) + '\n')


def parse_wr_stats(text):
    wr_by_order = {}
    wr_by_batch = {}
    all_rows = []
    section = 'order'
    for line in text.splitlines():
        if line.startswith('order '):
            section = 'order'
            continue
        if line.startswith('pages '):
            section = 'batch'
            continue
        if line and line[0].isdigit():
            p = line.split()
            vals = list(map(int, p[1:]))
            all_rows.append(vals)
            if section == 'order':
                wr_by_order[p[0]] = vals
            else:
                wr_by_batch[p[0]] = vals
    totals = [sum(c) for c in zip(*all_rows)] if all_rows else [0, 0, 0, 0]
    return wr_by_order, wr_by_batch, totals


def set_max_order_only(max_kb):
    max_order = (max_kb // 4).bit_length() - 1
    mask = ((1 << (max_order + 1)) - 1) & ~2
    put(D/'remote_order_mask', hex(mask))
    put(T/'enabled', 'always' if max_kb >= 2048 else 'never')
    for p in T.glob('hugepages-*kB/enabled'):
        sz = int(re.search(r'hugepages-(\d+)kB', p.parent.name)[1])
        put(p, 'always' if sz <= max_kb else 'never')


def configure_policy(max_kb, policy_name, args):
    if policy_name not in K12_POLICIES:
        raise ValueError(f'unknown policy: {policy_name} (allowed: {sorted(K12_POLICIES)})')
    jc, anon_cap, pebs, sp, age_sp, col, rec, cold_ro, bypass, pc = K12_POLICIES[policy_name]
    set_max_order_only(max_kb)
    put(D/'bypass_swapcache', bypass)
    if (D/'joint_cold_ro_swapcache').exists():
        put(D/'joint_cold_ro_swapcache', cold_ro)
    if PC.exists():
        put(PC, pc)
    put(D/'joint_ctl_enable', jc)
    if (D/'joint_anon_cap_enable').exists():
        put(D/'joint_anon_cap_enable', anon_cap)
    if (D/'mthp_age_split_enable').exists():
        put(D/'mthp_age_split_enable', 0)
    put(D/'mthp_recheck_enable', 0)
    put(D/'mthp_split_enable', 0)
    put(D/'mthp_collapse_orders', 0)
    put(D/'mthp_pebs_enable', 0)
    if (D/'mthp_pebs_load_period').exists():
        put(D/'mthp_pebs_load_period', args.pebs_load_period)
    if pebs:
        put(D/'mthp_pebs_enable', 1)
    if col and max_kb >= 16:
        put(D/'mthp_collapse_orders', 20 if max_kb >= 64 else 4)
    if sp and max_kb >= 16:
        put(D/'mthp_split_enable', 1)
    if rec and max_kb >= 16:
        put(D/'mthp_recheck_enable', 1)
    if age_sp and max_kb >= 64 and (D/'mthp_age_split_enable').exists():
        put(D/'mthp_age_split_enable', 1)


def snapshot(cg):
    stats = {}
    for line in (D/'mthp_stats').read_text().splitlines()[1:]:
        f = line.split()
        if len(f) == 3:
            stats['split' + f[0]] = int(f[1])
            stats['merge' + f[0]] = int(f[2])
        elif len(f) == 2:
            stats[f[0]] = int(f[1])
    wr_rows, _, totals = parse_wr_stats(WR.read_text())
    for k, v in zip(('write_wrs', 'read_wrs', 'write_bytes', 'read_bytes'), totals):
        stats[k] = v
    for ok in ('0', '2', '4', '9'):
        v = wr_rows.get(ok, [0, 0, 0, 0])
        stats[f'rd_bytes_o{ok}'] = v[3]
        stats[f'rd_wrs_o{ok}'] = v[1]
    events = dict(line.split() for line in (cg/'memory.events').read_text().splitlines())
    return dict(stats=stats, events=events,
                memory=int((cg/'memory.current').read_text()),
                swap=int((cg/'memory.swap.current').read_text()))


def wait_marker(proc, log, marker, timeout=600):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if log.exists():
            for line in log.read_text(errors='replace').splitlines():
                if line.startswith(marker + ' '):
                    return line
        if proc.poll() is not None:
            raise RuntimeError(f'{marker} missing in {log}: {log.read_text(errors="replace")[-1000:]}')
        time.sleep(0.05)
    raise TimeoutError(f'{marker} in {log}')


def parse_kv(line):
    out = {}
    for tok in line.split()[1:]:
        if '=' in tok:
            k, v = tok.split('=', 1)
            try:
                out[k] = float(v)
            except ValueError:
                out[k] = v
    return out


def run_one(args, mode, label, max_kb, policy, rep, outdir):
    configure_policy(max_kb, policy, args)
    cg = CG / f'hermit-{mode}-{os.getpid()}-{label}-r{rep}'
    user = pwd.getpwnam(args.user)

    def enter():
        put(cg/'cgroup.procs', os.getpid())
        os.initgroups(user.pw_name, user.pw_gid)
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)

    cg.mkdir(exist_ok=True)
    log = outdir / f'{mode}-{label}-r{rep}.log'
    proc = None
    is_o4 = policy.startswith('o4-')
    o4_point_kb = 4 if policy == 'o4-4k' else 16
    try:
        env = dict(os.environ, HOME=user.pw_dir,
                   ROCKSDB_THREADS='8',
                   ROCKSDB_SCAN1_PASSES=str(args.scan1_passes),
                   ROCKSDB_SCAN2_PASSES=str(args.scan2_passes),
                   ROCKSDB_SCAN_PASSES=str(args.scan1_passes),
                   ROCKSDB_POINT_OPS=str(args.point_ops),
                   ROCKSDB_POINT_SCAN_KEYS=str(args.point_scan_keys),
                   ROCKSDB_O4_SYNC='1' if is_o4 else '0',
                   MALLOC_MMAP_THRESHOLD_='2097152',
                   MALLOC_TOP_PAD_='67108864',
                   MALLOC_ARENA_MAX='1')
        cmd = ['taskset', '-c', args.cpus, str(args.bench), f'--{mode}', str(args.db)]
        with log.open('w') as out:
            proc = subprocess.Popen(cmd, env=env, preexec_fn=enter,
                                    stdout=out, stderr=subprocess.STDOUT)
        wait_marker(proc, log, 'READY', timeout=600)
        start = snapshot(cg)
        limit_bytes = int(start['memory'] * args.local_ratio)
        put(cg/'memory.max', limit_bytes)
        time.sleep(0.3)
        before = snapshot(cg)
        proc.send_signal(signal.SIGUSR2)
        if mode == 'k1' and is_o4:
            wait_marker(proc, log, 'PHASE1_DONE', timeout=600)
            set_max_order_only(o4_point_kb)
            proc.send_signal(signal.SIGUSR2)
            wait_marker(proc, log, 'PHASE2_DONE', timeout=600)
            set_max_order_only(max_kb)
            proc.send_signal(signal.SIGUSR2)
        done = wait_marker(proc, log, 'DONE', timeout=600)
        after = snapshot(cg)
        proc.send_signal(signal.SIGUSR2)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        if int(after['events'].get('oom_kill', 0)) or int(after['events'].get('oom', 0)):
            raise RuntimeError(f'OOM in {mode} {label}')
        kv = parse_kv(done)
        if kv.get('checksum_errors', 0) != 0 or kv.get('cache_misses', 0) != 0:
            raise RuntimeError(f'verify error in {mode} {label}: {done}')
        d = {k: v - before['stats'].get(k, 0) for k, v in after['stats'].items()}
        row = dict(
            mode=mode, label=label, max_kb=max_kb, policy=policy, rep=rep,
            total_sec=round(kv.get('total_sec', 0.0), 4),
            p12_sec=round(kv.get('p12_sec', kv.get('total_sec', 0.0)), 4),
            scan1_sec=round(kv.get('scan1_sec', kv.get('scan_sec', 0.0)), 4),
            point_sec=round(kv.get('point_sec', 0.0), 4),
            scan2_sec=round(kv.get('scan2_sec', 0.0), 4),
            point_p99_us=round(kv.get('point_p99_us', 0.0), 2),
            read_mib=round(d['read_bytes'] / 1048576.0, 2),
            write_mib=round(d['write_bytes'] / 1048576.0, 2),
            read_wrs=d['read_wrs'], write_wrs=d['write_wrs'],
            splits=d.get('split0', 0) + d.get('split2', 0) + d.get('split4', 0),
            pmd_splits=d.get('split_pmd_splits', 0),
            pmd_no_col=d.get('split_pmd_no_collision', 0),
            age_ok=d.get('age_split_succeeded', 0),
            rd_mib_o0=round(d.get('rd_bytes_o0', 0) / 1048576.0, 1),
            rd_mib_o9=round(d.get('rd_bytes_o9', 0) / 1048576.0, 1),
        )
        print(f'{mode} {label:12s} r{rep}: total={row["total_sec"]:6.2f}s '
              f'(p12={row["p12_sec"]:6.2f}s s1={row["scan1_sec"]:5.2f}s pt={row["point_sec"]:5.2f}s s2={row["scan2_sec"]:5.2f}s) '
              f'p99={row["point_p99_us"]:6.1f} rd={row["read_mib"]:7.1f}M wr={row["write_mib"]:7.1f}M '
              f'sp={row["splits"]:4d}(pmd={row["pmd_splits"]:3d},ag={row["age_ok"]:3d}) o9={row["rd_mib_o9"]:6.1f}M',
              flush=True)
        return row
    finally:
        if proc and proc.poll() is None:
            proc.kill()
            proc.wait()
        try:
            cg.rmdir()
        except OSError:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--mode', choices=('k1', 'k2'), required=True)
    ap.add_argument('--bench', type=Path, required=True)
    ap.add_argument('--db', type=Path, default=Path('/home/xwz/tier1-apps/data/rocksdb-db'))
    ap.add_argument('--output', type=Path, required=True)
    ap.add_argument('--configs', nargs='+', required=True,
                    help='items as label:max_kb:policy, e.g. s4:4:static s2048:2048:static full:2048:full-all o4-4k:2048:o4-4k')
    ap.add_argument('--repeats', type=int, default=1)
    ap.add_argument('--local-ratio', type=float, default=0.5)
    ap.add_argument('--scan1-passes', type=int, default=4)
    ap.add_argument('--scan2-passes', type=int, default=4)
    ap.add_argument('--point-ops', type=int, default=1500000)
    ap.add_argument('--point-scan-keys', type=int, default=1)
    ap.add_argument('--pebs-load-period', type=int, default=499)
    ap.add_argument('--pmd-min-samples', type=int, default=4)
    ap.add_argument('--pmd-collision-pct', type=int, default=200)
    ap.add_argument('--pmd-local-span', type=int, default=16)
    ap.add_argument('--pmd-collapse-guard', type=int, default=0)
    ap.add_argument('--task-stream-runs', type=int, default=3)
    ap.add_argument('--cpus', default='0-7')
    ap.add_argument('--user', default=os.environ.get('SUDO_USER', 'xwz'))
    args = ap.parse_args()

    args.output.mkdir(parents=True, exist_ok=True)
    base_knobs = {
        T/'khugepaged/scan_sleep_millisecs': 100,
        T/'khugepaged/pages_to_scan': 8192,
        D/'apt_reclaim': 'Y', D/'reclaim_mode': 1, D/'bypass_swapcache': 'Y',
        D/'retain_mthp_swapcache': 'N', D/'targeted_collapse_mode': 0,
        D/'coalesce_mode': 0, D/'mthp_cooldown_ms': 1000, D/'mthp_density_pct': 75,
        D/'mthp_prefetch_feedback': 0, D/'mthp_recheck_delay_ms': 200,
        D/'mthp_recheck_budget_pct': 25, D/'mthp_split_min_samples': 1,
        D/'mthp_split_max_hot_pct': 50, D/'mthp_split_min_cold_pct': 50,
        D/'mthp_split_min_order': 0, D/'mthp_split_stream_exempt': 1,
        D/'joint_stream_relax_mode': 2,
        D/'mthp_pmd_min_samples': args.pmd_min_samples,
        D/'mthp_pmd_collision_pct': args.pmd_collision_pct,
        D/'mthp_pmd_local_span': args.pmd_local_span,
        D/'mthp_pmd_collapse_guard': 'Y' if args.pmd_collapse_guard else 'N',
        D/'joint_task_stream_runs': args.task_stream_runs,
    }
    for k, v in base_knobs.items():
        if k.exists():
            put(k, v)

    parsed = []
    for item in args.configs:
        lbl, kb, pol = item.split(':')
        if pol not in K12_POLICIES:
            raise ValueError(f'unknown policy: {pol} (allowed: {sorted(K12_POLICIES)})')
        parsed.append((lbl, int(kb), pol))

    meta = dict(
        uname=os.uname().release,
        args={k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()},
        knobs={k.name: k.read_text().strip() for k in base_knobs if k.exists()},
    )
    (args.output / f'{args.mode}_meta.json').write_text(json.dumps(meta, indent=2) + '\n')

    csv_path = args.output / f'{args.mode}.csv'
    fieldnames = ['mode', 'label', 'max_kb', 'policy', 'rep', 'total_sec', 'p12_sec',
                  'scan1_sec', 'point_sec', 'scan2_sec', 'point_p99_us',
                  'read_mib', 'write_mib', 'read_wrs', 'write_wrs',
                  'splits', 'pmd_splits', 'pmd_no_col', 'age_ok', 'rd_mib_o0', 'rd_mib_o9']
    write_header = not csv_path.exists()
    rng = random.Random(20261207)
    try:
        with csv_path.open('a', newline='') as f:
            w = csv.DictWriter(f, fieldnames=fieldnames)
            if write_header:
                w.writeheader()
                f.flush()
            for rep in range(1, args.repeats + 1):
                order = list(parsed)
                rng.shuffle(order)
                for lbl, kb, pol in order:
                    row = run_one(args, args.mode, lbl, kb, pol, rep, args.output)
                    w.writerow(row)
                    f.flush()
    finally:
        if (D/'joint_cold_ro_swapcache').exists():
            put(D/'joint_cold_ro_swapcache', 0)
        if (D/'bypass_swapcache').exists():
            put(D/'bypass_swapcache', 'Y')
        if PC.exists():
            put(PC, 3)


if __name__ == '__main__':
    main()
