#!/usr/bin/env python3
"""Compare mTHP policies under one independently fixed budget per workload."""
import argparse
import os
from pathlib import Path
import pwd
import re
import signal
import subprocess
import time

from protocol import (CG, D, MAX_PAGES_KB, SDB6, T, WR, activate, add_protocol,
                      apply_budget, execute, put, MALLOC_ENV, order_total, per_op)
from run_breakdown import breakdown_rows, read_adc, read_swapin_cost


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


def read_sdb6_writes(swaps=Path('/proc/swaps'), block=Path('/sys/class/block')):
    # Preserve the historical CSV name. Field 7 counts sectors written.
    try:
        rows = swaps.read_text().splitlines()[1:]
    except FileNotFoundError:
        return int(SDB6.read_text().split()[6]) if SDB6.exists() else 0
    devices = {Path(row.split()[0]).resolve().name for row in rows
               if row.strip() and row.split()[1] == 'partition'}
    return sum(int((block / dev / 'stat').read_text().split()[6]) for dev in devices)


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
    mem = dict(line.split() for line in (cg/'memory.stat').read_text().splitlines())
    for key in ('workingset_refault_anon', 'pgmajfault', 'pgfault'):
        if key in mem:
            stats[key] = int(mem[key])
    cpu = dict(line.split() for line in (cg/'cpu.stat').read_text().splitlines())
    return dict(stats=stats, events=events, anon_thp=int(mem.get('anon_thp', 0)),
                cpu_usec=int(cpu['usage_usec']), wr_by_order=wr_by_order, wr_by_batch=wr_by_batch,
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


def pressure(cg, start, limit, record, timeout=180.0):
    record['ready'] = start
    def io_bytes():
        orders, batches, totals = parse_wr_stats(WR.read_text())
        if not orders and not batches:
            raise RuntimeError('no counters in wr_stats')
        return totals[2], totals[3]

    apply_budget(cg, limit)
    begin = time.monotonic()
    last = io_bytes()
    quiet = 0
    while quiet < 2:
        time.sleep(0.2)
        current = io_bytes()
        quiet = quiet + 1 if current == last else 0
        last = current
        record['pressure_wait_sec'] = time.monotonic() - begin
        if record['pressure_wait_sec'] >= timeout and quiet < 2:
            raise TimeoutError(f'RDMA read_bytes or write_bytes still changing after {timeout} seconds')
    record['pressure'] = snapshot(cg)
    record['pressure_memory_mib'] = record['pressure']['memory'] / (1 << 20)
    if any(int(record['pressure']['events'].get(k, 0)) for k in ('oom', 'oom_kill')):
        raise RuntimeError('OOM while applying memory.max')


def phase_state(proc, ready, cg, previous):
    # Read pagemap without faulting the benchmark pages back into RAM.
    fields = dict(tok.split('=', 1) for tok in ready.split()[1:])
    pages = int(fields['pages'])
    if int(fields['pid']) != proc.pid or pages != 131072:
        raise ValueError('unexpected phase geometry or pid')
    state = snapshot(cg)
    with open(f'/proc/{proc.pid}/pagemap', 'rb') as f:
        f.seek(int(fields['base'], 0) // 4096 * 8)
        raw = f.read(pages * 8)
    if len(raw) != pages * 8:
        raise RuntimeError('incomplete pagemap')
    # Use the two high bits of each pagemap entry. Do not persist PFNs.
    positions = bytes(item >> 62 for item in memoryview(raw).cast('Q'))
    state.update(page_counts(positions, previous[0] if previous else None,
                             int(fields.get('sparse_offset', 0))))
    previous[:] = [positions]
    return state


def page_counts(positions, previous, sparse_offset=0):
    pages = len(positions)
    state = {}
    for bank in range(2):
        # Two adjacent 4 KiB subpages per 64 KiB are the sparse trace targets.
        base = bank * (pages // 2)
        counts = {}
        for offset in range(16):
            group = 'target' if sparse_offset <= offset < sparse_offset + 2 else 'other'
            now = positions[base + offset:base + pages // 2:16]
            for name, bit in [('present', 2), ('swapped', 1)]:
                key = f'{group}_{name}'
                counts[key] = counts.get(key, 0) + now.count(bit)
            if previous:
                old = previous[base + offset:base + pages // 2:16]
                for name, a, b in [('out', 2, 1), ('in', 1, 2)]:
                    key = f'{group}_{name}'
                    counts[key] = counts.get(key, 0) + sum(
                        x == a and y == b for x, y in zip(old, now))
        state[f'bank{bank}'] = counts
    return state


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


def run_cell(args, cell, limit_bytes, record):
    app, max_kb, policy, rep, _ = cell
    outdir = args.output
    s5 = Path('/home/xwz/hermit-results/stage5-b1-2x2-20261202/scripts')
    r3 = Path('/home/xwz/hermit-results/final-a64-faultcol-20261203/revision/scripts')
    t1 = Path('/home/xwz/tier1-apps')
    cmds = {
        'rocks': [str(r3/'rocksdb-p50'), '--run', str(t1/'data/rocksdb-db')],
        'faiss': [str(t1/'faiss-venv/bin/python3'), str(r3/'faiss_bench.py'),
                  '--index', str(t1/'data/faiss-ivf.index'), '--nq', str(args.faiss_nq)],
        'silo': [str(args.silo_bin or s5/'silo-dbtest'), '--bench', 'ycsb', '--db-type', 'ndb-proto2',
                 '--num-threads', '8', '--scale-factor', '6144', '--runtime', str(args.silo_sec),
                 '--bench-opts', f'--workload-mix {args.silo_mix}'],
        'gapbs-bc': [str(t1/'bin/gapbs-bc'), '-g', '22', '-k', '16', '-n', '1', '-v', '-i', '1'],
        'gapbs-sssp': [str(t1/'bin/gapbs-sssp'), '-g', '22', '-k', '16', '-n', '2', '-v'],
        'seq': [str(s5/'phase_bench'), 'seq'],
        'phase': [str(s5/'phase_bench'), 'phase'],
    }
    staged = app == 'phase' and args.phase_bin is not None
    if staged:
        cmds['phase'] = [str(args.phase_bin), args.trace, str(args.phase_ops)]
    record['cmd'] = cmds[app]
    cg = CG / f'hermit-sweep-{os.getpid()}-{app}-{max_kb}k-{policy}-r{rep}'
    user = pwd.getpwnam(args.user)

    def enter():
        put(cg/'cgroup.procs', os.getpid())
        os.initgroups(user.pw_name, user.pw_gid)
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)

    cg.mkdir()
    log = outdir / f'{app}-{max_kb}k-{policy}-r{rep}.log'
    proc = None
    try:
        env = dict(os.environ, HOME=user.pw_dir, OPENBLAS_NUM_THREADS='1',
                   OMP_NUM_THREADS='8', FAISS_THREADS='8', ROCKSDB_THREADS='8',
                   ROCKSDB_OPS=str(args.rocks_ops), ROCKSDB_SCAN_KEYS='32',
                   **MALLOC_ENV)
        if staged:
            env.update(PHASE_WRITE_PCT=str(args.phase_write_pct),
                       PHASE_SPARSE_OFFSET=str(args.phase_sparse_offset))
        with log.open('w') as out:
            proc = subprocess.Popen(['taskset', '-c', args.cpus, *cmds[app]], env=env,
                                    preexec_fn=enter, stdout=out, stderr=subprocess.STDOUT)
        ready = wait_marker(proc, log, 'READY', timeout=600)
        start = snapshot(cg)
        if limit_bytes is None:
            record['ready'] = start
            return start
        pressure(cg, start, limit_bytes, record)
        if staged:
            previous = []
            record['initial'] = phase_state(proc, ready, cg, previous)
            proc.send_signal(signal.SIGUSR2)
            record['first'] = wait_marker(proc, log, 'STAGE0', interval=0.002)
            record['pre_action'] = phase_state(proc, ready, cg, previous)
        if args.design == 'residency':
            record['action'] = activate(cell)
        if args.breakdown:
            put(D/'adc_enable', 1)
            put(D/'swapin_cost_enable', 1)
            adc_before, cost_before = read_adc(), read_swapin_cost()
        before = record['before'] = snapshot(cg)
        proc.send_signal(signal.SIGUSR2)
        if staged:
            record['second'] = wait_marker(proc, log, 'STAGE1', interval=0.002)
            record['post_second'] = phase_state(proc, ready, cg, previous)
            record['before_third'] = snapshot(cg)
            proc.send_signal(signal.SIGUSR2)
        done = wait_marker(proc, log, 'DONE', timeout=600, interval=0.005)
        after = record['after'] = snapshot(cg)
        if staged:
            record['final'] = phase_state(proc, ready, cg, previous)
            record['third'] = wait_marker(proc, log, 'STAGE2')
        if args.breakdown:
            adc_after, cost_after = read_adc(), read_swapin_cost()
            put(D/'adc_enable', 0)
            put(D/'swapin_cost_enable', 0)
        proc.send_signal(signal.SIGUSR2)
        if proc.wait(timeout=30):
            raise RuntimeError(f'benchmark failed: {done}')
        if int(after['events'].get('oom_kill', 0)) or int(after['events'].get('oom', 0)):
            raise RuntimeError(f'OOM in {app} {max_kb}k {policy}')
        delta = {k: v - before['stats'].get(k, 0) for k, v in after['stats'].items()}
        if staged:
            # Exclude traffic during the pagemap observation between measured stages.
            for key in delta:
                delta[key] -= (record['before_third']['stats'].get(key, 0)
                               - record['post_second']['stats'].get(key, 0))
        rate, run_sec, p99 = parse_done(app, done)
        # GAPBS reports seconds per invocation. Older seq binaries only emit rate.
        count = re.search(r'\bops=(\d+)\b', done)
        ops = int(count[1]) if count else (
            args.rocks_ops if app == 'rocks' else args.faiss_nq if app == 'faiss'
            else round(rate * run_sec))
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
            splits=order_total(delta, 'split'), merges=order_total(delta, 'merge'),
            **per_op(delta, ops),
            stream_skip=delta.get('split_stream_skip', 0),
            sam5s=delta.get('split_after_merge_5s', 0),
            mas5s=delta.get('merge_after_split_5s', 0),
            pmd_splits=delta.get('split_pmd_splits', 0),
            pmd_pressure=delta.get('split_pmd_pressure', 0),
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
            wr_to_cache=delta.get('cr_wr_to_cache', 0),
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
        row['limit_bytes'] = limit_bytes
        outputs = {'sweep.csv': [row]}
        if args.breakdown:
            adc, cost = breakdown_rows(app, max_kb, policy, rep, rate, run_sec, p99,
                                       adc_before, adc_after, cost_before, cost_after, delta)
            outputs.update({'adc_breakdown.csv': adc, 'order_cost.csv': cost})
        return outputs
    finally:
        if proc and proc.poll() is None:
            proc.kill()
            proc.wait()
        try:
            cg.rmdir()
        except OSError:
            pass


def silo_mix(value):
    parts = value.split(',')
    if len(parts) != 4 or not all(x.isdecimal() for x in parts) or sum(map(int, parts)) != 100:
        raise argparse.ArgumentTypeError('expected read,write,rmw,scan percentages summing to 100')
    return ','.join(str(int(x)) for x in parts)


def build_arg_parser():
    ap = argparse.ArgumentParser()
    ap.add_argument('--output', type=Path, required=True)
    ap.add_argument('--apps', nargs='+',
                    choices=['rocks', 'faiss', 'silo', 'gapbs-bc', 'gapbs-sssp', 'seq', 'phase'],
                    default=['rocks', 'faiss', 'silo', 'gapbs-bc', 'gapbs-sssp', 'seq'])
    ap.add_argument('--policies', nargs='+')
    ap.add_argument('--max-pages', nargs='+', type=int)
    ap.set_defaults(default_policies=['hermit-sc', 'static', 'plan2-ac', 'plan2-coldro', 'split-coldro'],
                    default_caps=MAX_PAGES_KB)
    ap.add_argument('--repeats', type=int, default=2)
    add_protocol(ap)
    ap.add_argument('--phase-bin', type=Path, help='compiled tests/mthp/phase.c')
    ap.add_argument('--trace', choices=('dsd', 'sds', 'ddd', 'sss', 'dsd-new'), default='dsd')
    ap.add_argument('--phase-ops', type=int, default=1 << 20)
    ap.add_argument('--rocks-ops', type=int, default=1000000)
    ap.add_argument('--faiss-nq', type=int, default=10000)
    ap.add_argument('--silo-bin', type=Path, help='rebuilt Silo dbtest executable')
    ap.add_argument('--silo-sec', type=int, default=20)
    ap.add_argument('--silo-mix', type=silo_mix, default='80,20,0,0')
    ap.add_argument('--phase-write-pct', type=int, choices=range(101),
                    default=os.getenv('PHASE_WRITE_PCT', '0'))
    ap.add_argument('--phase-sparse-offset', type=int, choices=range(15),
                    default=os.getenv('PHASE_SPARSE_OFFSET', '0'))
    ap.add_argument('--cpus', default='0-7')
    ap.add_argument('--user', default=os.environ.get('SUDO_USER', 'xwz'))
    return ap


def main(breakdown=False):
    ap = build_arg_parser()
    if breakdown:
        ap.set_defaults(apps=['rocks', 'faiss', 'silo', 'seq'], default_caps=[2048],
                        default_policies=['static', 'plan2', 'full', 'full-age'])
    args = ap.parse_args()
    args.breakdown = breakdown
    if args.design == 'residency' and 'phase' in args.apps and not args.phase_bin:
        ap.error('phase residency requires --phase-bin compiled from phase.c')
    if args.phase_bin and ('phase' not in args.apps or not 65536 <= args.phase_ops <= 2**31):
        ap.error('use --phase-bin with phase and 65536..2147483648 operations per stage')
    execute(args, run_cell)


if __name__ == '__main__':
    main()
