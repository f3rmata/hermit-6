#!/usr/bin/env python3
"""Full 9-max-page-size x 6-workload x 3-policy sweep at 50% local/remote ratio."""
import argparse
import csv
import json
import os
from pathlib import Path
import pwd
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

MAX_PAGES_KB = (4, 16, 32, 64, 128, 256, 512, 1024, 2048)

# (joint_ctl, split_enable, collapse_enable, recheck_enable, pebs_enable,
#  age_split, anon_cap, cold_ro_mode, retain_mthp, bypass_swapcache, page_cluster)
POLICIES = {
    'static':              (0, 0, 0, 0, 0, 0, 0, 0, 'N', 'Y', 3),
    'hermit-sc':           (0, 0, 0, 0, 0, 0, 0, 0, 'N', 'N', 0),
    'plan2':               (1, 0, 0, 0, 0, 0, 0, 0, 'N', 'Y', 3),
    'plan2-ac':            (1, 0, 0, 0, 0, 0, 1, 0, 'N', 'Y', 3),
    'plan2-coldro':        (1, 0, 0, 0, 0, 0, 1, 1, 'N', 'Y', 3),
    'plan2-coldro-retain': (1, 0, 0, 0, 0, 0, 1, 1, 'Y', 'Y', 3),
    'residency-only':      (0, 1, 0, 0, 1, 1, 0, 0, 'N', 'Y', 3),
    'residency-full':      (0, 1, 1, 1, 1, 1, 0, 0, 'N', 'Y', 3),
    'split-only':          (1, 1, 0, 0, 1, 1, 1, 0, 'N', 'Y', 3),
    'split-coldro':        (1, 1, 0, 0, 1, 1, 1, 1, 'N', 'Y', 3),
    'split-coldro-retain': (1, 1, 0, 0, 1, 1, 1, 1, 'Y', 'Y', 3),
    'full':                (1, 1, 1, 1, 1, 0, 0, 0, 'N', 'Y', 3),
    'full-age':            (1, 1, 1, 1, 1, 1, 0, 0, 'N', 'Y', 3),
    'full-all':            (1, 1, 1, 1, 1, 1, 1, 0, 'N', 'Y', 3),
    'full-coldro':         (1, 1, 1, 1, 1, 1, 1, 1, 'N', 'Y', 3),
}


def put(path, value):
    path.write_text(str(value) + '\n')


def parse_wr_stats(text):
    wr_by_order = {}
    wr_by_batch = {}
    rows = []
    section = 'order'
    for line in text.splitlines():
        if line.startswith('order '):
            section = 'order'
            continue
        if line.startswith('pages '):
            section = 'batch'
            continue
        if line and line[0].isdigit():
            parts = line.split()
            vals = list(map(int, parts[1:]))
            rows.append(vals)
            if section == 'order':
                wr_by_order[parts[0]] = vals
            else:
                wr_by_batch[parts[0]] = vals
    totals = [sum(col) for col in zip(*rows)] if rows else [0, 0, 0, 0]
    return wr_by_order, wr_by_batch, totals


def read_sdb6_writes():
    if not SDB6.exists():
        return 0
    parts = SDB6.read_text().split()
    return int(parts[6]) if len(parts) > 6 else 0


def setting(path):
    text = path.read_text().strip()
    sel = re.search(r'\[([^]]+)\]', text)
    return sel[1] if sel else text


def snapshot(cg):
    stats = {}
    for line in (D/'mthp_stats').read_text().splitlines()[1:]:
        fields = line.split()
        if len(fields) == 3:
            order, splits, merges = fields
            stats['split' + order] = int(splits)
            stats['merge' + order] = int(merges)
        elif len(fields) == 2:
            stats[fields[0]] = int(fields[1])
    if (D/'mthp_recheck_stats').exists():
        for line in (D/'mthp_recheck_stats').read_text().splitlines():
            fields = line.split()
            if len(fields) == 2:
                stats['recheck_' + fields[0]] = int(fields[1])
    if (D/'joint_cold_ro_stats').exists():
        for line in (D/'joint_cold_ro_stats').read_text().splitlines():
            fields = line.split()
            if len(fields) == 2:
                stats['cr_' + fields[0]] = int(fields[1])
    wr_by_order, wr_by_batch, totals = parse_wr_stats(WR.read_text())
    for key, value in zip(('write_wrs', 'read_wrs', 'write_bytes', 'read_bytes'), totals):
        stats[key] = value
    for ord_k in ('0', '2', '4', '9'):
        v = wr_by_order.get(ord_k, [0, 0, 0, 0])
        stats[f'rd_wrs_o{ord_k}'] = v[1]
        stats[f'wr_wrs_o{ord_k}'] = v[0]
        stats[f'rd_bytes_o{ord_k}'] = v[3]
        stats[f'wr_bytes_o{ord_k}'] = v[2]
    stats['sdb6_writes'] = read_sdb6_writes()
    kp_col = T / 'khugepaged/pages_collapsed'
    if kp_col.exists():
        stats['pages_collapsed'] = int(kp_col.read_text().strip())
    for line in Path('/proc/vmstat').read_text().splitlines():
        if line.startswith('thp_collapse_alloc '):
            stats['thp_collapse_alloc'] = int(line.split()[1])
            break
    events = dict(line.split() for line in (cg/'memory.events').read_text().splitlines())
    swap_peak = int((cg/'memory.swap.peak').read_text()) if (cg/'memory.swap.peak').exists() else 0
    return dict(stats=stats, events=events, wr_by_order=wr_by_order, wr_by_batch=wr_by_batch,
                swap=int((cg/'memory.swap.current').read_text()),
                swap_peak=swap_peak,
                memory=int((cg/'memory.current').read_text()))


def wait_marker(proc, log, marker, timeout=600, interval=0.1):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        if log.exists():
            for line in log.read_text(errors='replace').splitlines():
                if line.startswith(marker + ' '):
                    return line
        if proc.poll() is not None:
            raise RuntimeError(f'{marker} missing in {log}: {log.read_text(errors="replace")[-1500:]}')
        time.sleep(interval)
    raise TimeoutError(f'{marker} in {log}')


def configure_max_page(max_kb, policy_name, pebs_period=None, age_split_override=None):
    if policy_name not in POLICIES:
        raise ValueError(f'unknown policy: {policy_name} (allowed: {sorted(POLICIES)})')
    jc, sp, col, rec, pebs, age_sp, anon_cap, cold_ro, retain, bypass, pc = POLICIES[policy_name]
    if age_split_override is not None and sp:
        age_sp = age_split_override
    max_order = (max_kb // 4).bit_length() - 1
    mask = ((1 << (max_order + 1)) - 1) & ~2
    put(D/'remote_order_mask', hex(mask))
    put(D/'bypass_swapcache', bypass)
    if (D/'retain_mthp_swapcache').exists():
        put(D/'retain_mthp_swapcache', retain)
    if (D/'joint_cold_ro_swapcache').exists():
        put(D/'joint_cold_ro_swapcache', cold_ro)
    if PC.exists():
        put(PC, pc)
    put(T/'enabled', 'always' if max_kb >= 2048 else 'never')
    for p in T.glob('hugepages-*kB/enabled'):
        sz = int(re.search(r'hugepages-(\d+)kB', p.parent.name)[1])
        put(p, 'always' if sz <= max_kb else 'never')
    put(D/'joint_ctl_enable', jc)
    if (D/'joint_anon_cap_enable').exists():
        put(D/'joint_anon_cap_enable', anon_cap)
    if (D/'mthp_age_split_enable').exists():
        put(D/'mthp_age_split_enable', 0)
    put(D/'mthp_recheck_enable', 0)
    put(D/'mthp_split_enable', 0)
    put(D/'mthp_collapse_orders', 0)
    put(D/'mthp_pebs_enable', 0)
    if (D/'mthp_pebs_load_period').exists() and pebs_period is not None:
        put(D/'mthp_pebs_load_period', pebs_period)
    if pebs:
        put(D/'mthp_pebs_enable', 1)
    if col and max_kb >= 16:
        orders = 20 if max_kb >= 64 else 4
        put(D/'mthp_collapse_orders', orders)
    if sp and max_kb >= 16:
        put(D/'mthp_split_enable', 1)
    if rec and max_kb >= 16:
        put(D/'mthp_recheck_enable', 1)
    if age_sp and max_kb >= 64 and (D/'mthp_age_split_enable').exists():
        put(D/'mthp_age_split_enable', 1)


def parse_done(app, line):
    fields = {}
    for tok in line.split():
        if '=' in tok:
            k, v = tok.split('=', 1)
            try:
                fields[k] = float(v)
            except ValueError:
                fields[k] = v
    if 'checksum_errors' in fields and fields['checksum_errors'] != 0:
        raise RuntimeError(f'checksum error in {app}: {line}')
    if app == 'faiss':
        rate = fields['qps']
        run_sec = fields['run_sec']
        p99 = fields.get('read_p99_us', 0.0)
    elif app in ('rocks', 'silo', 'seq', 'phase'):
        rate = fields['ops_per_sec']
        run_sec = fields['run_sec']
        p99 = fields.get('read_p99_us', 0.0)
    elif app in ('gapbs-bc', 'gapbs-sssp'):
        run_sec = fields['sec']
        rate = 1.0 / run_sec if run_sec > 0 else 0.0
        p99 = 0.0
    else:
        raise ValueError(app)
    return rate, run_sec, p99


def run_cell(args, app, max_kb, policy, rep, outdir):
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
    cg = CG / f'hermit-sweep-{os.getpid()}-{app}-{max_kb}k-{policy}-r{rep}'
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
        ready = wait_marker(proc, log, 'READY', timeout=600)
        start = snapshot(cg)
        limit_bytes = int(start['memory'] * args.local_ratio)
        put(cg/'memory.max', limit_bytes)
        time.sleep(0.3)
        before = snapshot(cg)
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
            raise RuntimeError(f'OOM in {app} {max_kb}k {policy}')
        delta = {k: v - before['stats'].get(k, 0) for k, v in after['stats'].items()}
        rate, run_sec, p99 = parse_done(app, done)
        am, asw = after['memory'] / 1048576.0, after['swap'] / 1048576.0
        row = dict(
            app=app, max_kb=max_kb, policy=policy, rep=rep,
            ready_mib=round(start['memory'] / 1048576.0, 1),
            limit_mib=round(limit_bytes / 1048576.0, 1),
            local_pct=round(100.0 * am / max(1.0, am + asw), 1),
            rate=round(rate, 4), run_sec=round(run_sec, 4), p99_us=round(p99, 2),
            read_mib=round(delta['read_bytes'] / 1048576.0, 2),
            write_mib=round(delta['write_bytes'] / 1048576.0, 2),
            read_wrs=delta['read_wrs'], write_wrs=delta['write_wrs'],
            splits=delta['split0'] + delta['split2'] + delta['split4'],
            merges=delta['merge2'] + delta['merge4'],
            stream_skip=delta.get('split_stream_skip', 0),
            sam5s=delta.get('split_after_merge_5s', 0),
            mas5s=delta.get('merge_after_split_5s', 0),
            pmd_splits=delta.get('split_pmd_splits', 0),
            pmd_nosample=delta.get('split_pmd_nosample', 0),
            evictions=delta.get('region_evictions', 0),
            age_large=delta.get('age_pte_large', 0),
            age_sparse=delta.get('age_pte_sparse', 0),
            age_pmd=delta.get('age_pmd_young', 0),
            age_enq=delta.get('age_split_enqueued', 0),
            age_proc=delta.get('age_split_processed', 0),
            age_ok=delta.get('age_split_succeeded', 0),
            pmd_cap_skip=delta.get('split_pmd_cap_skip', 0),
            pmd_no_col=delta.get('split_pmd_no_collision', 0),
            pmd_col_blk=delta.get('pmd_collapse_blocked', 0),
            split_no_ord=delta.get('split_no_order', 0),
            pages_col=delta.get('pages_collapsed', 0),
            thp_col_alloc=delta.get('thp_collapse_alloc', 0),
            rd_wrs_o0=delta.get('rd_wrs_o0', 0),
            rd_wrs_o9=delta.get('rd_wrs_o9', 0),
            ro_to_cache=delta.get('cr_ro_to_cache', 0),
            wr_direct_o0=delta.get('cr_wr_direct_o0', 0),
            stream_direct=delta.get('cr_stream_direct', 0),
            cache_hits=delta.get('cr_cache_hits', 0),
            clean_reclaim_pages=delta.get('cr_clean_reclaim_pages', 0),
            swap_peak_mib=round(after.get('swap_peak', 0) / 1048576.0, 1),
            sdb6_writes=delta.get('sdb6_writes', 0),
        )
        print(f'{app:10s} {max_kb:4d}K {policy:12s} r{rep}: rate={rate:10.2f} sec={run_sec:6.2f} '
              f'p99={p99:7.1f} rd={row["read_mib"]:7.1f}M wr={row["write_mib"]:7.1f}M '
              f'sp={row["splits"]:4d}(pmd={row["pmd_splits"]:3d},ag={row["age_ok"]:3d}) '
              f'roC={row["ro_to_cache"]:7d} cln={row["clean_reclaim_pages"]:7d} '
              f'o9r={row["rd_wrs_o9"]:5d} swpPk={row["swap_peak_mib"]:6.1f}M sdb6={row["sdb6_writes"]}', flush=True)
        return row
    finally:
        if proc and proc.poll() is None:
            proc.kill()
            proc.wait()
        try:
            cg.rmdir()
        except OSError:
            pass


def build_arg_parser():
    ap = argparse.ArgumentParser()
    ap.add_argument('--output', type=Path, required=True)
    ap.add_argument('--apps', nargs='+',
                    default=['rocks', 'faiss', 'silo', 'gapbs-bc', 'gapbs-sssp', 'seq'])
    ap.add_argument('--policies', nargs='+',
                    default=['hermit-sc', 'static', 'plan2-ac', 'plan2-coldro', 'split-coldro'])
    ap.add_argument('--max-pages', nargs='+', type=int, default=list(MAX_PAGES_KB))
    ap.add_argument('--repeats', type=int, default=2)
    ap.add_argument('--local-ratio', type=float, default=0.5)
    ap.add_argument('--stream-exempt', type=int, choices=(0, 1), default=1)
    ap.add_argument('--relax-mode', type=int, choices=(0, 1, 2), default=2)
    ap.add_argument('--prefetch-feedback', type=int, choices=(0, 1), default=0)
    ap.add_argument('--pebs-load-period', type=int, default=499)
    ap.add_argument('--split-min-order', type=int, choices=(0, 2, 4), default=0)
    ap.add_argument('--pmd-max-cap', type=int, default=2)
    ap.add_argument('--pmd-min-samples', type=int, default=4)
    ap.add_argument('--pmd-collision-pct', type=int, default=200)
    ap.add_argument('--pmd-local-span', type=int, default=16)
    ap.add_argument('--pmd-collapse-guard', type=int, choices=(0, 1), default=0)
    ap.add_argument('--task-stream-runs', type=int, default=3)
    ap.add_argument('--age-split', type=int, choices=(0, 1), default=None)
    ap.add_argument('--rocks-ops', type=int, default=1000000)
    ap.add_argument('--faiss-nq', type=int, default=10000)
    ap.add_argument('--silo-sec', type=int, default=10)
    ap.add_argument('--cpus', default='0-7')
    ap.add_argument('--user', default=os.environ.get('SUDO_USER', 'xwz'))
    return ap


def read_knobs(paths):
    out = {}
    for p in paths:
        if p.exists():
            try:
                out[p.name] = p.read_text().strip()
            except OSError:
                pass
    return out


def main():
    ap = build_arg_parser()
    args = ap.parse_args()
    for pol in args.policies:
        if pol not in POLICIES:
            raise ValueError(f'unknown policy: {pol} (allowed: {sorted(POLICIES)})')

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
        D/'mthp_pmd_min_samples': args.pmd_min_samples,
        D/'mthp_pmd_collision_pct': args.pmd_collision_pct,
        D/'mthp_pmd_local_span': args.pmd_local_span,
        D/'mthp_pmd_collapse_guard': 'Y' if args.pmd_collapse_guard else 'N',
        D/'joint_task_stream_runs': args.task_stream_runs,
        D/'mthp_split_stream_exempt': args.stream_exempt,
        D/'joint_stream_relax_mode': args.relax_mode,
    }
    for k, v in base_knobs.items():
        if k.exists():
            put(k, v)

    meta = dict(
        uname=os.uname().release,
        args={k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()},
        knobs=read_knobs(list(base_knobs.keys()) + [D/'effective_order_mask', D/'joint_cold_ro_swapcache', PC]),
    )
    (args.output / 'run_meta.json').write_text(json.dumps(meta, indent=2) + '\n')

    csv_path = args.output / 'sweep.csv'
    fieldnames = ['app', 'max_kb', 'policy', 'rep', 'ready_mib', 'limit_mib', 'local_pct',
                  'rate', 'run_sec', 'p99_us', 'read_mib', 'write_mib', 'read_wrs',
                  'write_wrs', 'splits', 'merges', 'stream_skip', 'sam5s', 'mas5s',
                  'pmd_splits', 'pmd_nosample', 'evictions', 'age_large', 'age_sparse',
                  'age_pmd', 'age_enq', 'age_proc', 'age_ok', 'pmd_cap_skip',
                  'pmd_no_col', 'pmd_col_blk', 'split_no_ord', 'pages_col',
                  'thp_col_alloc', 'rd_wrs_o0', 'rd_wrs_o9',
                  'ro_to_cache', 'wr_direct_o0', 'stream_direct', 'cache_hits',
                  'clean_reclaim_pages', 'swap_peak_mib', 'sdb6_writes']
    write_header = not csv_path.exists()
    try:
        with csv_path.open('a', newline='') as f:
            w = csv.DictWriter(f, fieldnames=fieldnames)
            if write_header:
                w.writeheader()
                f.flush()
            for app in args.apps:
                for max_kb in args.max_pages:
                    for rep in range(1, args.repeats + 1):
                        pols = args.policies if rep % 2 else list(reversed(args.policies))
                        for pol in pols:
                            row = run_cell(args, app, max_kb, pol, rep, args.output)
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


if __name__ == '__main__':
    main()
