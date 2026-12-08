#!/usr/bin/env python3
"""Latency breakdown runner using Hermit ADC (26 stages) and per-order swapin_cost_stats."""
import argparse
import csv
import os
from pathlib import Path
import pwd
import signal
import subprocess
import time

from sweep_all import CG, D, T, configure_max_page, parse_done, put, snapshot, wait_marker


def read_adc():
    out = {}
    for line in (D/'adc_stats').read_text().splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 3:
            out[parts[0]] = (int(parts[1]), int(parts[2]))
    return out


def read_swapin_cost():
    vals = {}
    for line in (D/'swapin_cost_stats').read_text().splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].startswith('order'):
            vals[parts[0]] = int(parts[1])
    out = {}
    for order in range(10):
        f = vals.get(f'order{order}_faults', 0)
        ns = vals.get(f'order{order}_ns', 0)
        out[order] = (f, ns)
    return out


def run_one(args, app, max_kb, policy, rep, outdir):
    s5 = Path('/home/xwz/hermit-results/stage5-b1-2x2-20261202/scripts')
    r3 = Path('/home/xwz/hermit-results/final-a64-faultcol-20261203/revision/scripts')
    t1 = Path('/home/xwz/tier1-apps')
    cmds = {
        'rocks': [str(r3/'rocksdb-p50'), '--run', str(t1/'data/rocksdb-db')],
        'faiss': [str(t1/'faiss-venv/bin/python3'), str(r3/'faiss_bench.py'),
                  '--index', str(t1/'data/faiss-ivf.index'), '--nq', str(args.faiss_nq)],
        'silo': [str(s5/'silo-dbtest'), '--bench', 'ycsb', '--db-type', 'ndb-proto2',
                 '--num-threads', '8', '--scale-factor', '6144', '--runtime', str(args.silo_sec),
                 '--bench-opts', '--workload-mix 5,0,0,95'],
        'gapbs-bc': [str(t1/'bin/gapbs-bc'), '-g', '22', '-k', '16', '-n', '1', '-v', '-i', '1'],
        'gapbs-sssp': [str(t1/'bin/gapbs-sssp'), '-g', '22', '-k', '16', '-n', '2', '-v'],
        'seq': [str(s5/'phase_bench'), 'seq'],
        'phase': [str(s5/'phase_bench'), 'phase'],
    }
    configure_max_page(max_kb, policy, args.pebs_load_period, args.age_split)
    cg = CG / f'hermit-brk-{os.getpid()}-{app}-{max_kb}k-{policy}-r{rep}'
    user = pwd.getpwnam(args.user)

    def enter():
        put(cg/'cgroup.procs', os.getpid())
        os.initgroups(user.pw_name, user.pw_gid)
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)

    cg.mkdir(exist_ok=True)
    log = outdir / f'{app}-{max_kb}k-{policy}-r{rep}.log'
    proc = None
    try:
        env = dict(os.environ, HOME=user.pw_dir, OPENBLAS_NUM_THREADS='1',
                   OMP_NUM_THREADS='8', FAISS_THREADS='8', ROCKSDB_THREADS='8',
                   ROCKSDB_OPS=str(args.rocks_ops), ROCKSDB_SCAN_KEYS='32',
                   MALLOC_MMAP_THRESHOLD_='2097152', MALLOC_TOP_PAD_='67108864',
                   MALLOC_ARENA_MAX='4')
        with log.open('w') as out:
            proc = subprocess.Popen(['taskset', '-c', args.cpus, *cmds[app]], env=env,
                                    preexec_fn=enter, stdout=out, stderr=subprocess.STDOUT)
        wait_marker(proc, log, 'READY', timeout=600)
        start = snapshot(cg)
        limit_bytes = int(start['memory'] * args.local_ratio)
        put(cg/'memory.max', limit_bytes)
        time.sleep(0.3)

        put(D/'adc_enable', 1)
        put(D/'swapin_cost_enable', 1)
        before = snapshot(cg)
        adc_before = read_adc()
        cost_before = read_swapin_cost()

        proc.send_signal(signal.SIGUSR2)
        done = wait_marker(proc, log, 'DONE', timeout=600)

        adc_after = read_adc()
        cost_after = read_swapin_cost()
        after = snapshot(cg)
        put(D/'adc_enable', 0)
        put(D/'swapin_cost_enable', 0)

        proc.send_signal(signal.SIGUSR2)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        if int(after['events'].get('oom_kill', 0)) or int(after['events'].get('oom', 0)):
            raise RuntimeError(f'OOM in {app} {max_kb}k {policy}')

        rate, run_sec, p99 = parse_done(app, done)
        delta = {k: v - before['stats'].get(k, 0) for k, v in after['stats'].items()}
        adc_rows = []
        for stage, (c1, ns1) in adc_after.items():
            c0, ns0 = adc_before.get(stage, (0, 0))
            dc, dns = c1 - c0, ns1 - ns0
            adc_rows.append(dict(
                app=app, max_kb=max_kb, policy=policy, rep=rep,
                rate=round(rate, 4), run_sec=round(run_sec, 4), p99_us=round(p99, 2),
                stage=stage, count=dc, total_ns=dns,
                avg_ns=round(dns / dc, 1) if dc > 0 else 0.0,
            ))
        cost_rows = []
        for order, (f1, ns1) in cost_after.items():
            f0, ns0 = cost_before.get(order, (0, 0))
            df, dns = f1 - f0, ns1 - ns0
            if df > 0:
                cost_rows.append(dict(
                    app=app, max_kb=max_kb, policy=policy, rep=rep,
                    order=order, size_kb=4 << order, faults=df,
                    total_ns=dns, avg_us=round(dns / df / 1000.0, 3),
                ))
        pf_ns = next((r['total_ns'] for r in adc_rows if r['stage'] == 'do_swap_page'), 0)
        pf_cnt = next((r['count'] for r in adc_rows if r['stage'] == 'do_swap_page'), 0)
        rec_ns = next((r['total_ns'] for r in adc_rows if r['stage'] == 'reclaim_folio_list'), 0)
        rd_ns = next((r['total_ns'] for r in adc_rows if r['stage'] == 'backend_poll_load'), 0)
        wr_ns = next((r['total_ns'] for r in adc_rows if r['stage'] == 'backend_write'), 0)
        print(f'[BRK] {app:10s} {max_kb:4d}K {policy:8s} r{rep}: rate={rate:10.2f} p99={p99:7.1f} '
              f'pf={pf_cnt:7d}({pf_ns/1e6:7.1f}ms) rec={rec_ns/1e6:7.1f}ms '
              f'rd_poll={rd_ns/1e6:7.1f}ms wr={wr_ns/1e6:7.1f}ms '
              f'sp={delta["split0"]+delta["split2"]+delta["split4"]:4d}(pmd={delta.get("split_pmd_splits",0):3d})',
              flush=True)
        return adc_rows, cost_rows
    finally:
        try:
            put(D/'adc_enable', 0)
            put(D/'swapin_cost_enable', 0)
        except OSError:
            pass
        if proc and proc.poll() is None:
            proc.kill()
            proc.wait()
        try:
            cg.rmdir()
        except OSError:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--output', type=Path, required=True)
    ap.add_argument('--apps', nargs='+', default=['rocks', 'faiss', 'silo', 'seq'])
    ap.add_argument('--policies', nargs='+', default=['static', 'plan2', 'full', 'full-age'])
    ap.add_argument('--max-pages', nargs='+', type=int, default=[2048])
    ap.add_argument('--repeats', type=int, default=2)
    ap.add_argument('--local-ratio', type=float, default=0.5)
    ap.add_argument('--stream-exempt', type=int, choices=(0, 1), default=1)
    ap.add_argument('--relax-mode', type=int, choices=(0, 1, 2), default=2)
    ap.add_argument('--prefetch-feedback', type=int, choices=(0, 1), default=0)
    ap.add_argument('--pebs-load-period', type=int, default=499)
    ap.add_argument('--split-min-order', type=int, choices=(0, 2, 4), default=0)
    ap.add_argument('--pmd-max-cap', type=int, default=2)
    ap.add_argument('--age-split', type=int, choices=(0, 1), default=None)
    ap.add_argument('--rocks-ops', type=int, default=1000000)
    ap.add_argument('--faiss-nq', type=int, default=10000)
    ap.add_argument('--silo-sec', type=int, default=10)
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
        D/'mthp_prefetch_feedback': args.prefetch_feedback, D/'mthp_recheck_delay_ms': 200,
        D/'mthp_recheck_budget_pct': 25, D/'mthp_split_min_samples': 1,
        D/'mthp_split_max_hot_pct': 50, D/'mthp_split_min_cold_pct': 50,
        D/'mthp_split_min_order': args.split_min_order,
        D/'mthp_pmd_split_max_cap': args.pmd_max_cap,
        D/'mthp_split_stream_exempt': args.stream_exempt,
        D/'joint_stream_relax_mode': args.relax_mode,
    }
    for k, v in base_knobs.items():
        if k.exists():
            put(k, v)

    adc_csv = args.output / 'adc_breakdown.csv'
    cost_csv = args.output / 'order_cost.csv'
    adc_fields = ['app', 'max_kb', 'policy', 'rep', 'rate', 'run_sec', 'p99_us',
                  'stage', 'count', 'total_ns', 'avg_ns']
    cost_fields = ['app', 'max_kb', 'policy', 'rep', 'order', 'size_kb',
                   'faults', 'total_ns', 'avg_us']

    with adc_csv.open('a', newline='') as fa, cost_csv.open('a', newline='') as fc:
        wa = csv.DictWriter(fa, fieldnames=adc_fields)
        wc = csv.DictWriter(fc, fieldnames=cost_fields)
        if adc_csv.stat().st_size == 0:
            wa.writeheader()
            fa.flush()
        if cost_csv.stat().st_size == 0:
            wc.writeheader()
            fc.flush()
        for app in args.apps:
            for max_kb in args.max_pages:
                for rep in range(1, args.repeats + 1):
                    pols = args.policies if rep % 2 else list(reversed(args.policies))
                    for pol in pols:
                        arows, crows = run_one(args, app, max_kb, pol, rep, args.output)
                        wa.writerows(arows)
                        wc.writerows(crows)
                        fa.flush()
                        fc.flush()


if __name__ == '__main__':
    main()
