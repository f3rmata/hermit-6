"""Shared settings, budgets and paired execution for Hermit mTHP experiments."""
from contextlib import contextmanager
import csv
import json
import os
from pathlib import Path
import random
import re
import time
from typing import NamedTuple

D = Path('/sys/kernel/debug/hermit')
T = Path('/sys/kernel/mm/transparent_hugepage')
WR = Path('/sys/module/rswap_client/parameters/wr_stats')
CG = Path('/sys/fs/cgroup')
MGLRU = Path('/sys/kernel/mm/lru_gen/enabled')
PC = Path('/proc/sys/vm/page-cluster')
SDB6 = Path('/sys/class/block/sdb6/stat')

MALLOC_ENV = dict(MALLOC_MMAP_THRESHOLD_='2097152', MALLOC_TOP_PAD_='67108864',
                  MALLOC_ARENA_MAX='4')


def order_total(stats, prefix):
    return sum(v for k, v in stats.items() if k.startswith(prefix) and k[len(prefix):].isdigit())


def per_op(stats, ops):
    if ops <= 0:
        raise ValueError('empty operation count')
    return dict(ops=ops, bytes_per_op=(stats['read_bytes'] + stats['write_bytes']) / ops,
                wrs_per_op=(stats['read_wrs'] + stats['write_wrs']) / ops)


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


def setting(path):
    text = path.read_text().strip()
    sel = re.search(r'\[([^]]+)\]', text)
    return sel[1] if sel else text


def common_settings(args):
    return {
        T/'khugepaged/scan_sleep_millisecs': 100,
        T/'khugepaged/pages_to_scan': 8192,
        D/'apt_reclaim': 'Y', D/'reclaim_mode': 1, D/'bypass_swapcache': 'Y',
        D/'retain_mthp_swapcache': 'N', D/'targeted_collapse_mode': 0,
        D/'coalesce_mode': 0, D/'mthp_cooldown_ms': 1000, D/'mthp_density_pct': 75,
        D/'mthp_prefetch_feedback': args.prefetch_feedback, D/'mthp_recheck_delay_ms': 200,
        D/'mthp_recheck_budget_pct': 25,
        D/'mthp_split_min_samples': 0 if args.design == 'evidence' else 1,
        D/'mthp_split_max_hot_pct': 50, D/'mthp_split_min_cold_pct': 50,
        D/'mthp_split_min_order': 2 if args.design == 'evidence' else (args.split_min_order or 0),
        D/'mthp_pmd_split_max_cap': args.pmd_max_cap,
        D/'mthp_pmd_min_samples': args.pmd_min_samples,
        D/'mthp_pmd_collision_pct': args.pmd_collision_pct,
        D/'mthp_pmd_local_span': args.pmd_local_span,
        D/'mthp_pmd_collapse_guard': 'Y' if args.pmd_collapse_guard else 'N',
        D/'joint_task_stream_runs': args.task_stream_runs,
        D/'mthp_split_stream_exempt': args.stream_exempt,
        D/'mthp_retained_min_order': args.retained_min_order,
        D/'joint_stream_relax_mode': args.relax_mode,
    }


# Keep joint control, allocation cap, read-only cache routing and sampling
# identical. Age-driven splitting and delayed recheck are separate factors.
RESIDENCY = ('sample', 'split', 'merge', 'both')
EVIDENCE = ('plan2-coldro', 'sample', 'split-no-pebs', 'split')
FACTORIAL = {'residency': RESIDENCY, 'evidence': EVIDENCE}
for name, split, merge in zip(RESIDENCY, (0, 1, 0, 1), (0, 0, 1, 1)):
    POLICIES[name] = (1, split, merge, 0, 1, 0, 1, 1, 'N', 'Y', 3)
POLICIES['split-no-pebs'] = (1, 1, 0, 0, 0, 0, 1, 1, 'N', 'Y', 3)
POLICIES['both-age'] = (1, 1, 1, 0, 1, 1, 1, 1, 'N', 'Y', 3)
POLICIES['both-recheck'] = (1, 1, 1, 1, 1, 0, 1, 1, 'N', 'Y', 3)
POLICIES['cache-pc3'] = (0, 0, 0, 0, 0, 0, 0, 0, 'N', 'N', 3)


class Cell(NamedTuple):
    app: str
    kb: int
    policy: str
    rep: int
    label: str = ''


def add_protocol(ap):
    ap.add_argument('--seed', type=int, default=20261213)
    ap.add_argument('--dry-run', action='store_true', help='print plan without accessing the host')
    group = ap.add_mutually_exclusive_group()
    group.add_argument('--budgets', type=Path, help='JSON object mapping each application to bytes')
    group.add_argument('--local-ratio', type=float, default=0.5,
                       help='fraction of a separate static 4 KiB READY calibration')
    ap.add_argument('--pebs-load-period', type=int, default=1999)
    ap.add_argument('--stream-exempt', type=int, choices=(0, 1), default=1)
    ap.add_argument('--relax-mode', type=int, choices=(0, 1, 2), default=2)
    ap.add_argument('--prefetch-feedback', type=int, choices=(0, 1), default=0)
    ap.add_argument('--split-min-order', type=int, choices=(0, 2, 4))
    ap.add_argument('--retained-min-order', type=int, choices=range(2, 10), default=2)
    ap.add_argument('--pmd-max-cap', type=int, default=2)
    ap.add_argument('--pmd-min-samples', type=int, default=4)
    ap.add_argument('--pmd-collision-pct', type=int, default=200)
    ap.add_argument('--pmd-local-span', type=int, default=16)
    ap.add_argument('--pmd-collapse-guard', type=int, choices=(0, 1), default=1)
    ap.add_argument('--task-stream-runs', type=int, default=3)
    ap.add_argument('--age-split', type=int, choices=(0, 1))
    ap.add_argument('--design', choices=('system', *FACTORIAL), default='system',
                    help='residency: split x merge after pressure; evidence: PEBS x split at 64 KiB')


def plan(args):
    if not 0 < args.local_ratio <= 1 or args.repeats < 1:
        raise ValueError('need 0 < local-ratio <= 1 and repeats >= 1')
    rng = random.Random(args.seed)
    cells = []
    preset = FACTORIAL.get(args.design)
    if preset and args.age_split is not None:
        raise ValueError('age-split is fixed in factorial designs')
    if args.design == 'evidence' and args.split_min_order is not None:
        raise ValueError('evidence uses the same minimum order 2 with and without samples')
    if hasattr(args, 'configs'):
        configs = []
        for item in args.configs:
            label, kb, pol = item.split(':')
            if not re.fullmatch(r'[a-zA-Z0-9_.-]+', label):
                raise ValueError('invalid config label')
            if pol in ('o4-4k', 'o4-16k'):
                if args.mode != 'k1' or int(kb) < (4 if pol == 'o4-4k' else 16):
                    raise ValueError('O4 requires K1 and a compatible scan cap')
            elif pol not in POLICIES:
                raise ValueError(f'unknown policy {pol}')
            configs.append(Cell(args.mode, int(kb), pol, 0, label))
        if len({c.label for c in configs}) != len(configs):
            raise ValueError('duplicate labels')
        if preset and (sorted(c.policy for c in configs) != sorted(preset)
                       or len({c.kb for c in configs}) != 1):
            raise ValueError(f'use {preset} at the same cap')
        for rep in range(1, args.repeats + 1):
            rng.shuffle(configs)
            cells.extend(c._replace(rep=rep) for c in configs)
    else:
        if preset and args.policies is not None:
            raise ValueError(f'{args.design} selects its own four policies')
        policies = preset or args.policies or args.default_policies
        caps = args.max_pages or ([64] if preset else args.default_caps)
        if set(policies) - POLICIES.keys():
            raise ValueError('unknown policy')
        for items in (policies, caps, args.apps):
            if len(set(items)) != len(items):
                raise ValueError(f'duplicate entries: {items}')
        for app in args.apps:
            for rep in range(1, args.repeats + 1):
                for kb in rng.sample(caps, len(caps)):
                    cells.extend(Cell(app, kb, pol, rep) for pol in rng.sample(policies, len(policies)))
    if any(c.kb not in MAX_PAGES_KB for c in cells):
        raise ValueError('invalid maximum page size')
    if args.design == 'evidence' and any(c.kb != 64 for c in cells):
        raise ValueError('evidence requires a 64 KiB cap to exclude PMD mappings')
    if args.design != 'evidence' and any(c.policy == 'split-no-pebs' for c in cells):
        raise ValueError('use --design evidence to permit splitting without samples')
    return cells


def check_budget(value):
    if type(value) is not int or value <= 0 or value % 4096:
        raise ValueError(f'expected positive page-aligned bytes, got {value!r}')
    return value


def calibrated_bytes(ready, ratio):
    if ready['swap'] or any(int(ready['events'].get(k, 0)) for k in ('oom', 'oom_kill')):
        raise RuntimeError('calibration already swapped or hit OOM')
    return check_budget(int(ready['memory'] * ratio) // 4096 * 4096)


def apply_budget(cg, limit):
    put(cg/'memory.max', check_budget(limit))
    if int(setting(cg/'memory.max')) != limit:
        raise RuntimeError('memory.max readback mismatch')


def policy_values(kb, name, age=None):
    jc, split, merge, rec, pebs, ageing, cap, cold, retain, bypass, pc = POLICIES[name]
    if age is not None and split:
        ageing = age
    return {
        D/'joint_ctl_enable': jc, D/'joint_anon_cap_enable': cap,
        D/'joint_cold_ro_swapcache': cold, D/'retain_mthp_swapcache': retain,
        D/'bypass_swapcache': bypass, PC: pc, D/'mthp_pebs_enable': pebs,
        D/'mthp_split_enable': split if kb >= 16 else 0,
        D/'mthp_collapse_orders': merge * (20 if kb >= 64 else 4 if kb >= 16 else 0),
        D/'mthp_age_split_enable': ageing if kb >= 64 else 0,
        D/'mthp_recheck_enable': rec if kb >= 16 else 0,
    }


def check_settings(expected):
    def normalize(value):
        return {'Y': '1', 'N': '0'}.get(str(value), str(value))
    actual = {}
    for path, value in expected.items():
        got = setting(path)
        if normalize(got) != normalize(value):
            raise RuntimeError(f'{path}: expected {value}, got {got}')
        actual[path.name] = got
    return actual


def activate(cell):
    # Do not restart PEBS or reset joint_ctl at the treatment boundary.
    values = policy_values(cell.kb, cell.policy)
    begin = time.monotonic_ns()
    for control in ('mthp_split_enable', 'mthp_collapse_orders'):
        put(D/control, values[D/control])
    elapsed = time.monotonic_ns() - begin
    return dict(change_ns=elapsed, controls=check_settings(values))


def set_max_order_only(kb):
    mask = ((1 << (kb // 4).bit_length()) - 1) & ~2
    put(D/'remote_order_mask', hex(mask))
    put(T/'enabled', 'always' if kb >= 2048 else 'never')
    for path in T.glob('hugepages-*kB/enabled'):
        size = int(re.search(r'hugepages-(\d+)kB', path.parent.name)[1])
        put(path, 'always' if size <= kb else 'never')
    if int(setting(D/'effective_order_mask'), 0) != mask:
        raise RuntimeError(f'backend order mask does not match {mask:#x}')
    return mask


@contextmanager
def configured(args):
    common = common_settings(args)
    common.update({D/'adc_enable': 0, D/'swapin_cost_enable': 0})
    common = {p: v for p, v in common.items() if p.exists()}
    paths = [*common, T/'enabled', *T.glob('hugepages-*kB/enabled'),
             D/'remote_order_mask', *policy_values(64, 'sample'), D/'mthp_pebs_load_period']
    saved = {p: setting(p) for p in paths}
    if args.design in FACTORIAL and not int(setting(MGLRU), 0) & 1:
        raise RuntimeError('factorial experiments require MGLRU')
    try:
        for p, value in common.items():
            put(p, value)
        if args.design == 'evidence':
            check_settings({D/'mthp_split_min_samples': 0, D/'mthp_split_min_order': 2})
        yield common
    finally:
        errors = []
        # Restore the period before enabling sampling again.
        for p, value in [(D/'mthp_pebs_enable', 0), *reversed(saved.items())]:
            try:
                if setting(p) != str(value):
                    put(p, value)
            except OSError as exc:
                errors.append(f'{p}: {exc}')
        if errors:
            raise RuntimeError('could not restore settings: ' + ', '.join(errors))


def prepare(args, cell):
    name = 'static' if cell.policy.startswith('o4-') else cell.policy
    if args.design == 'residency' and cell.rep:
        name = 'sample'
    values = policy_values(cell.kb, name, args.age_split)
    for control in ('mthp_age_split_enable', 'mthp_recheck_enable', 'mthp_split_enable',
                    'mthp_collapse_orders', 'mthp_pebs_enable'):
        put(D/control, 0)
    mask = set_max_order_only(cell.kb)
    put(D/'mthp_pebs_load_period', args.pebs_load_period)
    for path, value in values.items():
        put(path, value)
    values[D/'mthp_pebs_load_period'] = args.pebs_load_period
    return dict(order_mask=mask, controls=check_settings(values))


def append_rows(path, rows):
    if not rows:
        return
    with path.open('a', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        if not f.tell():
            writer.writeheader()
        writer.writerows(rows)


def execute(args, run):
    cells = plan(args)
    apps = list(dict.fromkeys(c.app for c in cells))
    budgets = {}
    if args.budgets:
        supplied = json.loads(args.budgets.read_text())
        budgets = {app: check_budget(supplied[app]) for app in apps}
    # phase.c allocates two banks but touches only one per stage.
    bank = 256 << 20 if getattr(args, 'phase_bin', None) else None
    if bank and budgets.get('phase', int(bank * args.local_ratio)) >= bank:
        raise ValueError('staged phase requires memory.max below one 256 MiB bank')
    calibration = [Cell(a, 4, 'static', 0, 'calibration') for a in apps if a not in budgets]
    meta = dict(args=vars(args), budgets=budgets, plan=[c._asdict() for c in calibration + cells])
    meta['malloc_env'] = MALLOC_ENV
    if bank:
        meta['phase_bank_bytes'] = bank
    meta['common'] = {str(k): v for k, v in common_settings(args).items()}
    meta['policies'] = {
        f'{c.policy}-{c.kb}k': {p.name: v for p, v in policy_values(
            c.kb, 'static' if c.policy.startswith('o4-') else c.policy, args.age_split).items()}
        for c in calibration + cells
    }
    if args.dry_run:
        print(json.dumps(meta, default=str, indent=2))
        return
    out = args.output
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise ValueError(f'use an empty directory for a new experiment: {out}')
    with (out/'run_meta.json').open('x') as f:
        json.dump(meta, f, default=str, indent=2)
    with configured(args) as common, (out/'runs.jsonl').open('x') as journal:
        def invoke(c, limit):
            record = dict(cell=c._asdict(), limit_bytes=limit)
            try:
                record.update(prepare(args, c))
                result = run(args, c, limit, record)
                if limit is None:
                    if bank and c.app == 'phase':
                        record['phase_bank_bytes'] = bank
                        result = dict(result, memory=bank)
                    result = calibrated_bytes(result, args.local_ratio)
                    record['calibrated_bytes'] = result
                record['status'] = 'ok'
                return result
            except BaseException as exc:
                record.update(status='failed', error=str(exc))
                raise
            finally:
                print(json.dumps(record), file=journal, flush=True)

        (out/'settings.json').write_text(json.dumps(
            dict(kernel=os.uname().release, settings={str(k): setting(k) for k in common}), indent=2))
        for c in calibration:
            budgets[c.app] = invoke(c, None)
        (out/'budgets.json').write_text(json.dumps(budgets, indent=2))
        for c in cells:
            result = invoke(c, budgets[c.app])
            for filename, rows in result.items():
                append_rows(out/filename, rows)
