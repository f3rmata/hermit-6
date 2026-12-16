#!/usr/bin/env python3
"""RocksDB K1 (scan, point, scan) and K2 (concurrent scan and point)."""
import argparse
import os
from pathlib import Path
import pwd
import signal
import subprocess
import time

from protocol import MALLOC_ENV, order_total, CG, activate, add_protocol, execute, put, set_max_order_only
from sweep_all import pressure, snapshot, wait_marker


def k1_boundary(proc, log, marker, kb, record, cg, treatment=None):
    record[marker] = wait_marker(proc, log, marker, interval=0.002)
    record[marker + '_state'] = snapshot(cg)
    # Same number of sysfs writes for a no-op and a real cap change.
    begin = time.monotonic_ns()
    mask = set_max_order_only(kb)
    record[marker + '_set_ns'] = time.monotonic_ns() - begin
    record[marker + '_mask'] = mask
    if treatment is not None:
        record['action'] = activate(treatment)
    record[marker + '_resume'] = snapshot(cg)
    proc.send_signal(signal.SIGUSR2)


def stage_stats(record):
    fields = {}
    for prefix, start, end in [('s1', 'before', 'PHASE1_DONE_state'),
                               ('pt', 'PHASE1_DONE_resume', 'PHASE2_DONE_state'),
                               ('s2', 'PHASE2_DONE_resume', 'after')]:
        a, b = record[start]['stats'], record[end]['stats']
        delta = {k: v - a.get(k, 0) for k, v in b.items()}
        for k in ('read_wrs', 'write_wrs'):
            fields[f'{prefix}_{k}'] = delta[k]
        for k in ('read_bytes', 'write_bytes', 'rd_bytes_o0', 'rd_bytes_o9'):
            fields[f'{prefix}_{k.replace("bytes", "mib")}'] = delta[k] / (1 << 20)
        fields[f'{prefix}_splits'] = order_total(delta, 'split')
    return fields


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


def run_one(args, cell, limit_bytes, record):
    mode, max_kb, policy, rep, label = cell
    outdir = args.output
    cg = CG / f'hermit-{mode}-{os.getpid()}-{label}-r{rep}'
    user = pwd.getpwnam(args.user)

    def enter():
        put(cg/'cgroup.procs', os.getpid())
        os.initgroups(user.pw_name, user.pw_gid)
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)

    cg.mkdir()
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
                   ROCKSDB_O4_SYNC='1' if mode == 'k1' else '0',
                   ROCKSDB_POINT_THREADS='4', ROCKSDB_SCAN_THREADS='4',
                   **MALLOC_ENV)
        cmd = ['taskset', '-c', args.cpus, str(args.bench), f'--{mode}', str(args.db)]
        with log.open('w') as out:
            proc = subprocess.Popen(cmd, env=env, preexec_fn=enter,
                                    stdout=out, stderr=subprocess.STDOUT)
        wait_marker(proc, log, 'READY', timeout=600)
        start = snapshot(cg)
        if limit_bytes is None:
            record['ready'] = start
            return start
        pressure(cg, start, limit_bytes, record)
        treatment = cell if args.design == 'residency' else None
        if mode == 'k2' and treatment:
            record['action'] = activate(cell)
        before = record['before'] = snapshot(cg)
        proc.send_signal(signal.SIGUSR2)
        if mode == 'k1':
            k1_boundary(proc, log, 'PHASE1_DONE', o4_point_kb if is_o4 else max_kb,
                        record, cg, treatment)
            k1_boundary(proc, log, 'PHASE2_DONE', max_kb, record, cg)
        done = wait_marker(proc, log, 'DONE', interval=0.005)
        after = record['after'] = snapshot(cg)
        proc.send_signal(signal.SIGUSR2)
        if proc.wait(timeout=30):
            raise RuntimeError(f'RocksDB failed: {done}')
        if int(after['events'].get('oom_kill', 0)) or int(after['events'].get('oom', 0)):
            raise RuntimeError(f'OOM in {mode} {label}')
        kv = parse_kv(done)
        if kv.get('checksum_errors', 0) != 0 or kv.get('cache_misses', 0) != 0:
            raise RuntimeError(f'verify error in {mode} {label}: {done}')
        d = {k: v - before['stats'].get(k, 0) for k, v in after['stats'].items()}
        row = dict(
            mode=mode, label=label, max_kb=max_kb, policy=policy, rep=rep,
            total_sec=round(kv.get('total_sec', 0.0), 6),
            p12_sec=round(kv.get('p12_sec', kv.get('total_sec', 0.0)), 4),
            scan1_sec=round(kv.get('scan1_sec', kv.get('scan_sec', 0.0)), 6),
            point_sec=round(kv.get('point_sec', 0.0), 6),
            scan2_sec=round(kv.get('scan2_sec', 0.0), 6),
            point_p99_us=round(kv.get('point_p99_us', 0.0), 2),
            read_mib=round(d['read_bytes'] / 1048576.0, 2),
            write_mib=round(d['write_bytes'] / 1048576.0, 2),
            read_wrs=d['read_wrs'], write_wrs=d['write_wrs'],
            splits=order_total(d, 'split'),
            pmd_splits=d.get('split_pmd_splits', 0),
            pmd_pressure=d.get('split_pmd_pressure', 0),
            pmd_no_col=d.get('split_pmd_no_collision', 0),
            age_ok=d.get('age_split_succeeded', 0),
            rd_mib_o0=round(d.get('rd_bytes_o0', 0) / 1048576.0, 1),
            rd_mib_o9=round(d.get('rd_bytes_o9', 0) / 1048576.0, 1),
        )
        row['limit_bytes'] = limit_bytes
        row['merges'] = order_total(d, 'merge')
        if mode == 'k1':
            work = kv['scan1_sec'] + kv['point_sec'] + kv['scan2_sec']
            row.update(stage_stats(record))
            row.update(p12_sec=round(kv['scan1_sec'] + kv['point_sec'], 6),
                       work_sec=round(work, 6),
                       nonwork_sec=round(kv['total_sec'] - work, 6),
                       cap_set_ns=record['PHASE1_DONE_set_ns'] + record['PHASE2_DONE_set_ns'])
        else:
            for key in ('scan_gib_s', 'point_ops_s', 'overlap_ratio', 'point_completed', 'scan_completed'):
                row[key] = kv[key]
        print(f'{mode} {label:12s} r{rep}: total={row["total_sec"]:6.2f}s '
              f'(p12={row["p12_sec"]:6.2f}s s1={row["scan1_sec"]:5.2f}s pt={row["point_sec"]:5.2f}s s2={row["scan2_sec"]:5.2f}s) '
              f'p99={row["point_p99_us"]:6.1f} rd={row["read_mib"]:7.1f}M wr={row["write_mib"]:7.1f}M '
              f'sp={row["splits"]:4d}(pmd={row["pmd_splits"]:3d},ag={row["age_ok"]:3d}) o9={row["rd_mib_o9"]:6.1f}M',
              flush=True)
        return {f'{mode}.csv': [row]}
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
    add_protocol(ap)
    ap.add_argument('--scan1-passes', type=int, default=4)
    ap.add_argument('--scan2-passes', type=int, default=4)
    ap.add_argument('--point-ops', type=int, default=1500000)
    ap.add_argument('--point-scan-keys', type=int, default=1)
    ap.add_argument('--cpus', default='0-7')
    ap.add_argument('--user', default=os.environ.get('SUDO_USER', 'xwz'))
    args = ap.parse_args()

    if (args.scan1_passes < 1 or args.scan2_passes < 0 or args.point_scan_keys < 1
            or args.point_ops < (4 if args.mode == 'k2' else 1)):
        ap.error('invalid scan or point workload')
    if args.mode == 'k2' and args.cpus != '0-7':
        ap.error('the K2 benchmark pins workers to CPUs 0-7')
    execute(args, run_one)


if __name__ == '__main__':
    main()
