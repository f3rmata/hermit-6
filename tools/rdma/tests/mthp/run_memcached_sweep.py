#!/usr/bin/env python3
"""Memcached + memtier_benchmark 9-order sweep & 26-stage ADC/per-order breakdown."""
import argparse
import csv
import json
import os
from pathlib import Path
import pwd
import re
import socket
import subprocess
import time

from sweep_all import CG, D, PC, POLICIES, T, configure_max_page, put, read_knobs, snapshot
from run_breakdown import read_adc, read_swapin_cost


def wait_port(host, port, timeout=30):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def parse_memtier_json(path):
    data = json.loads(Path(path).read_text())
    totals = data['ALL STATS']['Totals']
    gets = data['ALL STATS']['Gets']
    ops = float(totals.get('Ops/sec', 0.0))
    p99_ms = float(gets.get('Percentile Latencies', {}).get('p99.00', 0.0))
    if p99_ms == 0.0:
        p99_ms = float(totals.get('Percentile Latencies', {}).get('p99.00', 0.0))
    avg_ms = float(gets.get('Average Latency', totals.get('Average Latency', 0.0)))
    return ops, p99_ms * 1000.0, avg_ms * 1000.0


def run_one(args, max_kb, policy, rep, outdir):
    configure_max_page(max_kb, policy, args.pebs_load_period, args.age_split)
    cg = CG / f'hermit-mc-{os.getpid()}-{max_kb}k-{policy}-r{rep}'
    user = pwd.getpwnam(args.user)

    def enter():
        put(cg / 'cgroup.procs', os.getpid())
        os.initgroups(user.pw_name, user.pw_gid)
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)

    cg.mkdir(exist_ok=True)
    mc_log = outdir / f'memcached-{max_kb}k-{policy}-r{rep}.log'
    load_log = outdir / f'load-{max_kb}k-{policy}-r{rep}.log'
    run_log = outdir / f'run-{max_kb}k-{policy}-r{rep}.log'
    run_json = outdir / f'run-{max_kb}k-{policy}-r{rep}.json'
    mc_proc = None
    try:
        mc_cmd = [
            'taskset', '-c', args.server_cpus,
            args.memcached_bin,
            '-p', str(args.port),
            '-t', str(args.server_threads),
            '-m', str(args.mem_mb),
            '-c', '4096',
            '-o', 'modern',
        ]
        with mc_log.open('w') as out:
            mc_proc = subprocess.Popen(mc_cmd, preexec_fn=enter, stdout=out, stderr=subprocess.STDOUT)
        if not wait_port('127.0.0.1', args.port, timeout=20):
            raise RuntimeError(f'memcached failed to listen on {args.port}')

        # Load phase (sequential keys 1..keys, 100% SET)
        load_cmd = [
            'taskset', '-c', args.client_cpus,
            args.memtier_bin,
            '-s', '127.0.0.1', '-p', str(args.port),
            '-P', 'memcache_binary',
            '-t', str(args.client_threads), '-c', '16',
            '--ratio=1:0', '--key-pattern=P:P',
            '--key-minimum=1', f'--key-maximum={args.keys}',
            '-d', str(args.data_size),
            f'-n', str(args.keys // (args.client_threads * 16)),
            '--pipeline=16', '--hide-histogram',
        ]
        with load_log.open('w') as out:
            subprocess.run(load_cmd, stdout=out, stderr=subprocess.STDOUT, check=True, timeout=300)

        time.sleep(0.5)
        start = snapshot(cg)
        limit_bytes = int(start['memory'] * args.local_ratio)
        put(cg / 'memory.max', limit_bytes)
        time.sleep(1.0)

        if args.breakdown:
            put(D / 'adc_enable', 1)
            put(D / 'swapin_cost_enable', 1)
        before = snapshot(cg)
        adc_before = read_adc() if args.breakdown else None
        cost_before = read_swapin_cost() if args.breakdown else None

        # Run phase: skewed Gaussian key distribution (hot working set + cold tail), 5% SET / 95% GET
        t0 = time.monotonic()
        run_cmd = [
            'taskset', '-c', args.client_cpus,
            args.memtier_bin,
            '-s', '127.0.0.1', '-p', str(args.port),
            '-P', 'memcache_binary',
            '-t', str(args.client_threads), '-c', '16',
            '--ratio=1:19', '--key-pattern=G:G',
            '--key-minimum=1', f'--key-maximum={args.keys}',
            f'--key-stddev={args.key_stddev}',
            f'--key-median={args.keys // 2}',
            '-d', str(args.data_size),
            f'--test-time={args.test_sec}',
            '--json-out-file', str(run_json),
            '--hide-histogram',
        ]
        with run_log.open('w') as out:
            subprocess.run(run_cmd, stdout=out, stderr=subprocess.STDOUT, check=True, timeout=args.test_sec + 120)
        run_sec = time.monotonic() - t0

        adc_after = read_adc() if args.breakdown else None
        cost_after = read_swapin_cost() if args.breakdown else None
        after = snapshot(cg)
        if args.breakdown:
            put(D / 'adc_enable', 0)
            put(D / 'swapin_cost_enable', 0)

        if int(after['events'].get('oom_kill', 0)) or int(after['events'].get('oom', 0)):
            raise RuntimeError(f'OOM in memcached {max_kb}k {policy}')

        rate, p99_us, avg_us = parse_memtier_json(run_json)
        delta = {k: v - before['stats'].get(k, 0) for k, v in after['stats'].items()}
        row = dict(
            app='memcached', max_kb=max_kb, policy=policy, rep=rep,
            ready_mib=round(start['memory'] / (1 << 20), 1),
            limit_mib=round(limit_bytes / (1 << 20), 1),
            local_pct=round(100.0 * after['memory'] / max(1, after['memory'] + after['swap']), 1),
            rate=round(rate, 2), run_sec=round(run_sec, 3),
            p99_us=round(p99_us, 2), avg_us=round(avg_us, 2),
            read_mib=round(delta.get('read_bytes', 0) / (1 << 20), 2),
            write_mib=round(delta.get('write_bytes', 0) / (1 << 20), 2),
            read_wrs=delta.get('read_wrs', 0),
            write_wrs=delta.get('write_wrs', 0),
            splits=sum(delta.get(f'split{o}', 0) for o in (0, 2, 4, 6, 9)),
            merges=sum(delta.get(f'merge{o}', 0) for o in (0, 2, 4, 6, 9)),
            stream_skip=delta.get('split_stream_skip', 0),
            pmd_splits=delta.get('split_pmd_splits', 0),
            pmd_no_col=delta.get('split_pmd_no_collision', 0),
            age_ok=delta.get('age_split_succeeded', 0),
            pages_col=delta.get('pages_collapsed', 0),
            rd_wrs_o0=delta.get('rd_wrs_o0', 0),
            rd_wrs_o9=delta.get('rd_wrs_o9', 0),
            ro_to_cache=delta.get('cr_ro_to_cache', 0),
            wr_direct_o0=delta.get('cr_wr_direct_o0', 0),
            stream_direct=delta.get('cr_stream_direct', 0),
            cache_hits=delta.get('cr_cache_hits', 0),
            clean_reclaim_pages=delta.get('cr_clean_reclaim_pages', 0),
            swap_peak_mib=round(after.get('swap_peak', 0) / (1 << 20), 1),
            sdb6_writes=delta.get('sdb6_writes', 0),
        )
        print(f'memcached {max_kb:4d}K {policy:12s} r{rep}: rate={rate:10.1f} ops/s p99={p99_us:7.1f}us '
              f'rd={row["read_mib"]:7.1f}M wr={row["write_mib"]:7.1f}M '
              f'sp={row["splits"]:4d}(pmd={row["pmd_splits"]:3d},ag={row["age_ok"]:3d}) '
              f'roC={row["ro_to_cache"]:7d} cln={row["clean_reclaim_pages"]:7d} '
              f'swpPk={row["swap_peak_mib"]:6.1f}M sdb6={row["sdb6_writes"]}', flush=True)

        adc_rows, cost_rows = [], []
        if args.breakdown:
            for stage, (c1, ns1) in adc_after.items():
                c0, ns0 = adc_before.get(stage, (0, 0))
                dc, dns = c1 - c0, ns1 - ns0
                adc_rows.append(dict(
                    app='memcached', max_kb=max_kb, policy=policy, rep=rep,
                    rate=round(rate, 2), run_sec=round(run_sec, 3), p99_us=round(p99_us, 2),
                    stage=stage, count=dc, total_ns=dns,
                    avg_ns=round(dns / dc, 1) if dc > 0 else 0.0,
                ))
            for order, (f1, ns1) in cost_after.items():
                f0, ns0 = cost_before.get(order, (0, 0))
                df, dns = f1 - f0, ns1 - ns0
                if df > 0:
                    cost_rows.append(dict(
                        app='memcached', max_kb=max_kb, policy=policy, rep=rep,
                        order=order, size_kb=4 << order, faults=df, total_ns=dns,
                        avg_us=round(dns / df / 1000.0, 3),
                    ))
        return row, adc_rows, cost_rows
    finally:
        if mc_proc is not None and mc_proc.poll() is None:
            mc_proc.terminate()
            try:
                mc_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                mc_proc.kill()
                mc_proc.wait()
        try:
            cg.rmdir()
        except OSError:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--output', required=True)
    ap.add_argument('--policies', nargs='+',
                    default=['hermit-sc', 'static', 'plan2-ac', 'plan2-coldro', 'split-coldro'])
    ap.add_argument('--max-pages', nargs='+', type=int, default=[4, 16, 32, 64, 128, 256, 512, 1024, 2048])
    ap.add_argument('--repeats', type=int, default=1)
    ap.add_argument('--local-ratio', type=float, default=0.5)
    ap.add_argument('--pebs-load-period', type=int, default=499)
    ap.add_argument('--pmd-min-samples', type=int, default=4)
    ap.add_argument('--pmd-collision-pct', type=int, default=200)
    ap.add_argument('--pmd-local-span', type=int, default=16)
    ap.add_argument('--pmd-collapse-guard', type=int, choices=[0, 1], default=0)
    ap.add_argument('--age-split', type=int, choices=[0, 1], default=None)
    ap.add_argument('--breakdown', action='store_true')
    ap.add_argument('--memcached-bin', default='/home/xwz/bench/bin/memcached')
    ap.add_argument('--memtier-bin', default='/usr/bin/memtier_benchmark')
    ap.add_argument('--port', type=int, default=11211)
    ap.add_argument('--mem-mb', type=int, default=6144)
    ap.add_argument('--keys', type=int, default=3200000)
    ap.add_argument('--data-size', type=int, default=1024)
    ap.add_argument('--key-stddev', type=int, default=400000)
    ap.add_argument('--test-sec', type=int, default=20)
    ap.add_argument('--server-cpus', default='0-7')
    ap.add_argument('--server-threads', type=int, default=8)
    ap.add_argument('--client-cpus', default='8-15')
    ap.add_argument('--client-threads', type=int, default=8)
    ap.add_argument('--user', default='xwz')
    args = ap.parse_args()
    for pol in args.policies:
        if pol not in POLICIES:
            raise ValueError(f'unknown policy: {pol} (allowed: {sorted(POLICIES)})')

    outdir = Path(args.output)
    outdir.mkdir(parents=True, exist_ok=True)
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
        D/'joint_stream_relax_mode': 2, D/'joint_task_stream_runs': 3,
        D/'mthp_pmd_min_samples': args.pmd_min_samples,
        D/'mthp_pmd_collision_pct': args.pmd_collision_pct,
        D/'mthp_pmd_local_span': args.pmd_local_span,
        D/'mthp_pmd_collapse_guard': 'Y' if args.pmd_collapse_guard else 'N',
    }
    for k, v in base_knobs.items():
        if k.exists():
            put(k, v)
    meta = dict(
        uname=os.uname().release,
        args={k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()},
        knobs=read_knobs(list(base_knobs.keys()) + [D/'effective_order_mask', D/'joint_cold_ro_swapcache', PC]),
    )
    (outdir / 'run_meta.json').write_text(json.dumps(meta, indent=2) + '\n')

    rows, adc_all, cost_all = [], [], []
    csv_path = outdir / 'sweep.csv'
    write_header = not csv_path.exists()
    try:
        for max_kb in args.max_pages:
            for policy in args.policies:
                for rep in range(1, args.repeats + 1):
                    row, adc_r, cost_r = run_one(args, max_kb, policy, rep, outdir)
                    rows.append(row)
                    adc_all.extend(adc_r)
                    cost_all.extend(cost_r)
                    with csv_path.open('a', newline='') as f:
                        w = csv.DictWriter(f, fieldnames=list(row.keys()))
                        if write_header:
                            w.writeheader()
                            write_header = False
                        w.writerow(row)
                        f.flush()
    finally:
        if (D/'retain_mthp_swapcache').exists():
            put(D/'retain_mthp_swapcache', 'N')
        if (D/'joint_cold_ro_swapcache').exists():
            put(D/'joint_cold_ro_swapcache', 0)
        if (D/'bypass_swapcache').exists():
            put(D/'bypass_swapcache', 'Y')
        if PC.exists():
            put(PC, 3)

    if args.breakdown and adc_all:
        with (outdir / 'adc_breakdown.csv').open('w', newline='') as f:
            w = csv.DictWriter(f, fieldnames=list(adc_all[0].keys()))
            w.writeheader()
            w.writerows(adc_all)
    if args.breakdown and cost_all:
        with (outdir / 'order_cost.csv').open('w', newline='') as f:
            w = csv.DictWriter(f, fieldnames=list(cost_all[0].keys()))
            w.writeheader()
            w.writerows(cost_all)
    print(f'Wrote {csv_path} ({len(rows)} rows)')


if __name__ == '__main__':
    main()
