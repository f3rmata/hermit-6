#!/usr/bin/env python3
"""Memcached + memtier_benchmark 9-order sweep & 26-stage ADC/per-order breakdown."""
import argparse
import json
import math
import re
import os
from pathlib import Path
import pwd
import socket
import subprocess
import time

from protocol import MALLOC_ENV, order_total, per_op, CG, D, MAX_PAGES_KB, activate, add_protocol, execute, put
from sweep_all import pressure, snapshot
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


def shuffled_keys(n, seed):
    # A coprime stride visits every key once, interleaving the Gaussian
    # centre and tails even within a single slab. O(1) loader memory.
    stride = max(1, round(n * 0.61803398875))
    while math.gcd(stride, n) != 1:
        stride += 1
    for i in range(n):
        yield 1 + (seed + i * stride) % n


def load_keys(args):
    suffix = b' 0 0 %d\r\n' % args.data_size + b'x' * args.data_size + b'\r\n'
    with socket.create_connection(('127.0.0.1', args.port), timeout=30) as conn, \
            conn.makefile('rb') as stream:
        batch = []
        for i, key in enumerate(shuffled_keys(args.keys, args.seed), 1):
            batch.append(b'set hermit-%d' % key + suffix)
            if len(batch) == 128 or i == args.keys:
                conn.sendall(b''.join(batch))
                for _ in batch:
                    if stream.readline() != b'STORED\r\n':
                        raise RuntimeError('memcached SET failed during load')
                batch.clear()


def stats(port):
    with socket.create_connection(('127.0.0.1', port), timeout=10) as conn, \
            conn.makefile('rb') as stream:
        conn.sendall(b'stats\r\n')
        result = {}
        for line in stream:
            if line == b'END\r\n':
                return result
            _, name, val = line.split(maxsplit=2)
            if name in (b'evictions', b'curr_items', b'get_hits', b'get_misses', b'cmd_set'):
                result[name.decode()] = int(val)
    raise RuntimeError('incomplete memcached stats')


def check_stats(before, after):
    for name in ('evictions', 'get_misses'):
        if after[name] != before[name]:
            raise RuntimeError(f"memcached {name} changed: {before[name]} -> {after[name]}")
    return sum(after[k] - before[k] for k in ('get_hits', 'cmd_set'))


def run_client(args, seconds, output):
    cmd = ['taskset', '-c', args.client_cpus, args.memtier_bin, '-s', '127.0.0.1',
           '-p', str(args.port), '-P', 'memcache_binary',
           '-t', str(args.client_threads), '-c', '16',
           f'--ratio={args.set_get_ratio}', '--key-pattern=G:G', '--key-prefix=hermit-',
           '--key-minimum=1', f'--key-maximum={args.keys}',
           f'--key-stddev={args.key_stddev}', f'--key-median={args.keys // 2}',
           '-d', str(args.data_size), f'--test-time={seconds}',
           '--json-out-file', str(output), '--hide-histogram']
    with output.with_suffix('.log').open('w') as log:
        subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=True, timeout=seconds + 120)


def parse_memtier_json(path):
    data = json.loads(Path(path).read_text())
    totals = data['ALL STATS']['Totals']
    gets = data['ALL STATS']['Gets']
    for suffix in ('', '/sec'):
        counters = next((src for src in (gets, totals) if 'Misses' + suffix in src
                         and 'Hits' + suffix in src), None)
        if counters is not None:
            if float(counters['Misses' + suffix]) != 0 or not float(counters['Hits' + suffix]) > 0:
                raise RuntimeError(f'memtier misses or no hits in {path}')
            break
    else:
        raise RuntimeError(f'missing Hits/Misses in {path}')
    ops = float(totals['Ops/sec'])
    if not ops > 0:
        raise RuntimeError('empty memtier run')
    p99_ms = float(gets.get('Percentile Latencies', {}).get('p99.00', 0.0))
    if p99_ms == 0.0:
        p99_ms = float(totals.get('Percentile Latencies', {}).get('p99.00', 0.0))
    avg_ms = float(gets.get('Average Latency', totals.get('Average Latency', 0.0)))
    return ops, p99_ms * 1000.0, avg_ms * 1000.0


def run_one(args, cell, limit_bytes, record):
    _, max_kb, policy, rep, _ = cell
    outdir = args.output
    cg = CG / f'hermit-mc-{os.getpid()}-{max_kb}k-{policy}-r{rep}'
    user = pwd.getpwnam(args.user)

    def enter():
        put(cg / 'cgroup.procs', os.getpid())
        os.initgroups(user.pw_name, user.pw_gid)
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)

    cg.mkdir()
    mc_log = outdir / f'memcached-{max_kb}k-{policy}-r{rep}.log'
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
        if args.membind is not None:
            mc_cmd[:0] = ['numactl', f'--membind={args.membind}']
        record['cmd'] = mc_cmd
        with mc_log.open('w') as out:
            mc_proc = subprocess.Popen(mc_cmd, env=dict(os.environ, **MALLOC_ENV),
                                       preexec_fn=enter, stdout=out, stderr=subprocess.STDOUT)
        if not wait_port('127.0.0.1', args.port, timeout=20):
            raise RuntimeError(f'memcached failed to listen on {args.port}')

        load_keys(args)
        loaded = record['loaded'] = stats(args.port)
        if loaded['curr_items'] != args.keys or loaded['evictions']:
            raise RuntimeError(f'incomplete load or evictions: {loaded}')
        start = snapshot(cg)
        if mc_proc.poll() is not None:
            raise RuntimeError('memcached exited during load')
        if limit_bytes is None:
            record['ready'] = start
            return start
        pressure(cg, start, limit_bytes, record)
        if args.design == 'residency':
            record['action'] = activate(cell)

        if args.warmup_sec:
            warm = run_json.with_name('warm-' + run_json.name)
            run_client(args, args.warmup_sec, warm)
            parse_memtier_json(warm)
        initial = record['stats_before'] = stats(args.port)
        check_stats(loaded, initial)
        if args.breakdown:
            put(D / 'adc_enable', 1)
            put(D / 'swapin_cost_enable', 1)
        before = record['before'] = snapshot(cg)
        adc_before = read_adc() if args.breakdown else None
        cost_before = read_swapin_cost() if args.breakdown else None

        t0 = time.monotonic()
        run_client(args, args.test_sec, run_json)
        run_sec = time.monotonic() - t0

        adc_after = read_adc() if args.breakdown else None
        cost_after = read_swapin_cost() if args.breakdown else None
        after = record['after'] = snapshot(cg)
        if args.breakdown:
            put(D / 'adc_enable', 0)
            put(D / 'swapin_cost_enable', 0)

        if int(after['events'].get('oom_kill', 0)) or int(after['events'].get('oom', 0)):
            raise RuntimeError(f'OOM in memcached {max_kb}k {policy}')

        final = record['stats_after'] = stats(args.port)
        ops = check_stats(initial, final)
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
            splits=order_total(delta, 'split'), merges=order_total(delta, 'merge'),
            **per_op(delta, ops),
            stream_skip=delta.get('split_stream_skip', 0),
            pmd_splits=delta.get('split_pmd_splits', 0),
            pmd_pressure=delta.get('split_pmd_pressure', 0),
            pmd_no_col=delta.get('split_pmd_no_collision', 0),
            age_ok=delta.get('age_split_succeeded', 0),
            pages_col=delta.get('pages_collapsed', 0),
            rd_wrs_o0=delta.get('rd_wrs_o0', 0),
            rd_wrs_o9=delta.get('rd_wrs_o9', 0),
            ro_to_cache=delta.get('cr_ro_to_cache', 0),
            wr_to_cache=delta.get('cr_wr_to_cache', 0),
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
        row['limit_bytes'] = limit_bytes
        return {'sweep.csv': [row], 'adc_breakdown.csv': adc_rows, 'order_cost.csv': cost_rows}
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
    ap.add_argument('--output', type=Path, required=True)
    ap.add_argument('--policies', nargs='+')
    ap.add_argument('--max-pages', nargs='+', type=int)
    ap.add_argument('--repeats', type=int, default=1)
    ap.set_defaults(apps=['memcached'], default_caps=MAX_PAGES_KB,
                    default_policies=['hermit-sc', 'static', 'plan2-ac', 'plan2-coldro', 'split-coldro'])
    add_protocol(ap)
    ap.add_argument('--breakdown', action='store_true')
    ap.add_argument('--memcached-bin', default='/home/xwz/bench/bin/memcached')
    ap.add_argument('--memtier-bin', default='/usr/bin/memtier_benchmark')
    ap.add_argument('--port', type=int, default=11211)
    ap.add_argument('--mem-mb', type=int, default=6144)
    ap.add_argument('--keys', type=int, default=3200000)
    ap.add_argument('--data-size', type=int, default=1024)
    ap.add_argument('--key-stddev', type=int, default=400000)
    ap.add_argument('--warmup-sec', type=int, default=5)
    ap.add_argument('--set-get-ratio', default='1:19')
    ap.add_argument('--membind', type=int, help='explicit NUMA node for numactl')
    ap.add_argument('--test-sec', type=int, default=20)
    ap.add_argument('--server-cpus', default='0-7')
    ap.add_argument('--server-threads', type=int, default=8)
    ap.add_argument('--client-cpus', default='8-15')
    ap.add_argument('--client-threads', type=int, default=8)
    ap.add_argument('--user', default='xwz')
    args = ap.parse_args()
    if (args.warmup_sec < 0 or args.test_sec <= 0 or args.keys < 2 or args.key_stddev <= 0
            or args.data_size <= 0 or (args.membind is not None and args.membind < 0)
            or not re.fullmatch(r'[0-9]+:[1-9][0-9]*', args.set_get_ratio)):
        ap.error('invalid workload, need nonnegative SET and positive GET weights')
    execute(args, run_one)


if __name__ == '__main__':
    main()
