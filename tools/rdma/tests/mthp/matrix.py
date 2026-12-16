"""Run matched RDMA arms on a dedicated Hermit test boot. Requires root."""
import argparse
import gzip
import json
import os
from pathlib import Path
import pwd
import random
import re
import signal
import subprocess
import time

from protocol import MALLOC_ENV, order_total, apply_budget, calibrated_bytes, check_budget

D = Path('/sys/kernel/debug/hermit')
T = Path('/sys/kernel/mm/transparent_hugepage')
WR = Path('/sys/module/rswap_client/parameters/wr_stats')
CG = Path('/sys/fs/cgroup')
ARMS = {  # split, promotion orders, PEBS, prefetch evidence
    'off': (0, 0, 0, 1), 'samples': (0, 0, 1, 1),
    'split': (1, 0, 1, 1), 'merge': (0, 20, 1, 1),
    'both': (1, 20, 1, 1), 'without-feedback': (1, 20, 1, 0),
}


def put(path, value):
    path.write_text(str(value) + '\n')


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
        else:
            stats[fields[0]] = int(fields[1])
    if (D/'mthp_recheck_stats').exists():
        for line in (D/'mthp_recheck_stats').read_text().splitlines():
            fields = line.split()
            if len(fields) == 2:
                stats['recheck_' + fields[0]] = int(fields[1])
    wr = WR.read_text()
    totals = [sum(row) for row in zip(*(map(int, line.split()[1:])
              for line in wr.splitlines() if line[0].isdigit()))]
    for key, value in zip(('write_wrs', 'read_wrs', 'write_bytes', 'read_bytes'), totals):
        stats[key] = value
    ps = subprocess.run(['pgrep', '-x', 'khugepaged'], text=True, capture_output=True)
    stats['khugepaged_cpu_ns'] = (int(Path('/proc', ps.stdout.strip(), 'schedstat')
                                      .read_text().split()[0]) if ps.returncode == 0 else 0)
    events = dict(line.split() for line in (cg/'memory.events').read_text().splitlines())
    return dict(stats=stats, wr=wr, events=events,
                swap=int((cg/'memory.swap.current').read_text()),
                memory=int((cg/'memory.current').read_text()))


class ScanHistogram:
    """Count windows belonging to the gated benchmark's mm owner."""
    def __init__(self, pid):
        self.instance = Path('/sys/kernel/tracing/instances') / f'hermit-mthp-{pid}'
        self.event = self.instance / 'events/hermit_mthp/hermit_mthp_scan'
        self.owner = f' if owner == {pid}'
        self.pid = pid

    def command(self, action=''):
        # Opening trigger with O_TRUNC removes the histogram before the command.
        with (self.event/'trigger').open('a') as trigger:
            trigger.write('hist:keys=order,result' + action + self.owner + '\n')

    def prepare_sample(self):
        # Keep all visits to a fixed 1/32 of aligned 64 KiB address regions.
        # The independent histogram trigger still sees every owner-matched event.
        put(self.instance/'buffer_size_kb', 8192)
        put(self.instance/'trace_clock', 'mono')
        put(self.event/'filter', f'owner == {self.pid} && !(addr & 0x1f0000)')

    def save_sample(self, path):
        raw = (self.instance/'trace').read_text()
        with gzip.open(path, 'wt') as out:
            out.write(raw)
        header = re.search(r'entries-in-buffer/entries-written:\s*(\d+)/(\d+)', raw)
        if not header or header[1] != header[2] or '[LOST ' in raw:
            raise RuntimeError(f'incomplete address sample in {path}')

    def stop(self, path):
        self.command(':pause')
        raw = (self.event/'hist').read_text()
        path.write_text(raw)
        rows = re.findall(r'\{ order:\s*(\d+), result:\s*(\w+)\s*\}\s*hitcount:\s*(\d+)', raw)
        totals = re.search(r'Hits:\s*(\d+)\s+Entries:\s*(\d+)\s+Dropped:\s*(\d+)', raw)
        if not totals or tuple(map(int, totals.groups())) != (
                sum(int(count) for _, _, count in rows), len(rows), 0):
            raise RuntimeError(f'incomplete scan histogram in {path}')
        counts = {}
        for order, result, count in rows:
            group = counts.setdefault(order, {})
            if result in group:
                raise RuntimeError(f'duplicate histogram key in {path}')
            group[result] = int(count)
        return counts


def wait_marker(proc, log, marker, timeout=600, interval=.1):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        for line in log.read_text().splitlines():
            if line.startswith(marker + ' '):
                return line
        if proc.poll() is not None:
            raise RuntimeError(f'{marker} missing in {log}: {log.read_text()[-2000:]}')
        time.sleep(interval)
    raise TimeoutError(f'{marker} in {log}')


def cell(args, app, arm, directory, knobs, limit_bytes):
    calls = {'phase': [args.phase], 'rocks': [args.rocks, '--run', args.data/'rocksdb-db'],
             'faiss': [args.faiss_python, args.faiss, '--index', args.data/'faiss-ivf.index',
                       '--nq', str(args.queries)]}
    cg = CG / f'hermit-rmthp-{os.getpid()}-{app}-{arm}'
    user = pwd.getpwnam(args.user)

    def enter():
        put(cg/'cgroup.procs', os.getpid())
        os.initgroups(user.pw_name, user.pw_gid)
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)

    arm_vals = list(ARMS[arm])
    if args.max_page_kb is not None:
        if args.max_page_kb < 16:
            arm_vals[1] = 0
        elif args.max_page_kb < 64:
            arm_vals[1] = arm_vals[1] & 4
    for path, val in zip(knobs, arm_vals):
        put(path, val)
    directory.mkdir()
    cg.mkdir()
    proc = None
    hist = None
    scan = {}
    try:
        env = dict(os.environ, HOME=user.pw_dir, OPENBLAS_NUM_THREADS='1', FAISS_THREADS='8',
                   ROCKSDB_THREADS='8', ROCKSDB_OPS=str(args.ops), ROCKSDB_SCAN_KEYS='32', **MALLOC_ENV)
        log = directory/'application.log'
        with log.open('w') as out:
            proc = subprocess.Popen(['taskset', '-c', args.cpus, *calls[app]], env=env,
                                    preexec_fn=enter, stdout=out, stderr=subprocess.STDOUT)
        ready = wait_marker(proc, log, 'READY')
        if args.scan_diagnostics and f'pid={proc.pid}' not in ready.split():
            raise RuntimeError(f'benchmark PID does not match the trace owner: {ready}')
        start = snapshot(cg)
        if limit_bytes is None:
            (directory/'ready.json').write_text(json.dumps(start, indent=2))
            return calibrated_bytes(start, args.local_ratio)
        if args.scan_diagnostics:
            target = ScanHistogram(proc.pid)
            target.instance.mkdir()
            hist = target
            hist.prepare_sample()
            hist.command()
        apply_budget(cg, limit_bytes)
        if hist:
            scan['pressure'] = hist.stop(directory/'pressure.hist')
            hist.command(':clear')
        before = snapshot(cg)
        if hist:
            hist.command(':continue')
            put(hist.event/'enable', 1)
        proc.send_signal(signal.SIGUSR2)
        done = wait_marker(proc, log, 'DONE', interval=.005 if hist else .1)
        if hist:
            put(hist.event/'enable', 0)
            scan['timed'] = hist.stop(directory/'timed.hist')
        after = snapshot(cg)
        proc.send_signal(signal.SIGUSR2)
        if proc.wait(timeout=60):
            raise RuntimeError(log.read_text())
        delta = {k: v - before['stats'][k] for k, v in after['stats'].items()}
        record = dict(app=app, arm=arm, ready=ready, done=done, before_pressure=start,
                      before=before, after=after, delta=delta,
                      limit_mib=round(limit_bytes / (1 << 20), 2),
                      local_ratio=args.local_ratio, limit_bytes=limit_bytes,
                      controls={str(p): setting(p) for p in knobs})
        record['scan_sleep_ms'] = int(setting(T/'khugepaged/scan_sleep_millisecs'))
        if hist:
            hist.save_sample(directory/'timed.trace.gz')
            record.update(scan=scan, scan_owner=proc.pid)
        (directory/'result.json').write_text(json.dumps(record, indent=2) + '\n')
        if ('checksum_errors=0' not in done.split() or not delta['read_bytes'] or
                int(after['events']['oom_kill']) or int(after['events']['oom'])):
            raise RuntimeError(f'failed correctness or RDMA check in {directory}')
        print(app, arm, done, 'split', order_total(delta, 'split'),
              'merge', order_total(delta, 'merge'), flush=True)
    finally:
        if proc and proc.poll() is None:
            proc.kill()
            proc.wait()
        cg.rmdir()
        if hist:
            hist.instance.rmdir()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--output', type=Path, required=True)
    ap.add_argument('--phase', type=Path)
    ap.add_argument('--rocks', type=Path)
    ap.add_argument('--faiss', type=Path)
    ap.add_argument('--faiss-python', type=Path)
    ap.add_argument('--data', type=Path, required=True)
    ap.add_argument('--apps', nargs='+', choices=('phase', 'rocks', 'faiss'),
                    default=['phase', 'rocks', 'faiss'])
    ap.add_argument('--arms', nargs='+', choices=ARMS, default=list(ARMS))
    ap.add_argument('--user', default=os.environ.get('SUDO_USER'))
    ap.add_argument('--cpus', default='0-7')
    ap.add_argument('--ops', type=int, default=400000)
    ap.add_argument('--queries', type=int, default=20000)
    ap.add_argument('--scan-diagnostics', action='store_true')
    ap.add_argument('--scan-sleep-ms', type=int, default=100)
    ap.add_argument('--recheck-enable', type=int, choices=(0, 1), default=0)
    ap.add_argument('--recheck-delay-ms', type=int, default=200)
    ap.add_argument('--recheck-budget-pct', type=int, default=25)
    ap.add_argument('--split-min-samples', type=int, default=4)
    ap.add_argument('--split-max-hot-pct', type=int, default=50)
    ap.add_argument('--split-min-cold-pct', type=int, default=50)
    ap.add_argument('--max-page-kb', type=int,
                    choices=(4, 16, 32, 64, 128, 256, 512, 1024, 2048), default=None)
    ap.add_argument('--joint-ctl', type=int, choices=(0, 1), default=1)
    ap.add_argument('--seed', type=int, default=20261213)
    group = ap.add_mutually_exclusive_group()
    group.add_argument('--local-ratio', type=float, default=None)
    group.add_argument('--budgets', type=Path)
    args = ap.parse_args()
    limits = {'phase': 179 << 20, 'rocks': 2203 << 20, 'faiss': 1764 << 20}
    if args.local_ratio is not None and not 0 < args.local_ratio <= 1:
        ap.error('local ratio must be in (0, 1]')
    if args.budgets:
        limits = json.loads(args.budgets.read_text())
    budgets = {app: check_budget(limits[app]) for app in args.apps}
    commands = {'phase': [args.phase], 'rocks': [args.rocks],
                'faiss': [args.faiss, args.faiss_python]}
    for app in args.apps:
        if any(p is None or not p.is_file() for p in commands[app]):
            ap.error(f'provide the benchmark program paths for {app}')
    if not args.user or args.user == 'root' or os.getuid() != 0:
        ap.error('run under sudo from the benchmark user')
    if not int(Path('/sys/kernel/mm/lru_gen/enabled').read_text(), 0) & 1:
        raise RuntimeError('MGLRU must be active')
    knobs = [D/k for k in ('mthp_split_enable', 'mthp_collapse_orders',
                           'mthp_pebs_enable', 'mthp_prefetch_feedback')]
    common = {T/'enabled': 'never', T/'khugepaged/scan_sleep_millisecs': args.scan_sleep_ms,
              T/'khugepaged/pages_to_scan': 8192, D/'joint_ctl_enable': args.joint_ctl,
              D/'apt_reclaim': 'Y', D/'reclaim_mode': 1, D/'bypass_swapcache': 'Y',
              D/'remote_order_mask': '0x3fd', D/'retain_mthp_swapcache': 'N',
              D/'targeted_collapse_mode': 0, D/'coalesce_mode': 0,
              D/'mthp_cooldown_ms': 1000, D/'mthp_density_pct': 75}
    for key in ('mthp_age_split_enable', 'joint_cold_ro_swapcache', 'joint_anon_cap_enable'):
        if (D/key).exists():
            common[D/key] = 0
    if (D/'mthp_recheck_enable').exists():
        common[D/'mthp_recheck_delay_ms'] = args.recheck_delay_ms
        common[D/'mthp_recheck_budget_pct'] = args.recheck_budget_pct
        common[D/'mthp_recheck_enable'] = args.recheck_enable
    if (D/'mthp_split_min_samples').exists():
        common[D/'mthp_split_min_samples'] = args.split_min_samples
        common[D/'mthp_split_max_hot_pct'] = args.split_max_hot_pct
        common[D/'mthp_split_min_cold_pct'] = args.split_min_cold_pct
    if args.max_page_kb is not None:
        max_kb = args.max_page_kb
        max_order = (max_kb // 4).bit_length() - 1
        mask = ((1 << (max_order + 1)) - 1) & ~2
        common[D/'remote_order_mask'] = hex(mask)
        common[T/'enabled'] = 'always' if max_kb >= 2048 else 'never'
        for p in T.glob('hugepages-*kB/enabled'):
            sz = int(re.search(r'hugepages-(\d+)kB', p.parent.name)[1])
            common[p] = 'always' if sz <= max_kb else 'never'
    else:
        for p in T.glob('hugepages-*kB/enabled'):
            common[p] = 'always' if p.parent.name in ('hugepages-16kB', 'hugepages-64kB') else 'never'
    saved = {p: setting(p) for p in [*common, *knobs]}
    args.output.mkdir()
    try:
        for p, v in common.items():
            put(p, v)
        rng = random.Random(args.seed)
        if args.local_ratio is not None:
            for app in args.apps:
                budgets[app] = cell(args, app, 'off', args.output / (app + '-calibration'),
                                    knobs, None)
        (args.output/'budgets.json').write_text(json.dumps(budgets, indent=2))
        order = {app: rng.sample(args.arms, len(args.arms)) for app in args.apps}
        (args.output/'order.json').write_text(json.dumps(order, indent=2))
        for app, arms in order.items():
            for arm in arms:
                cell(args, app, arm, args.output / (app + '-' + arm), knobs, budgets[app])
    finally:
        for p, v in reversed(saved.items()):
            put(p, v)


if __name__ == '__main__':
    main()
