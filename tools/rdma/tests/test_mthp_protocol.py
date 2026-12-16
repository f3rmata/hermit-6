"""Exercise the mTHP experiment protocol without a privileged test host."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

HERE = Path(__file__).parent / 'mthp'
sys.path.insert(0, str(HERE))
try:
    import protocol as p
    import run_k1_k2 as k
    import sweep_all as sweep
finally:
    sys.path.pop(0)


def args_for(out, *extra):
    return sweep.build_arg_parser().parse_args(
        ['--output', str(out), '--apps', 'rocks', 'faiss', '--design', 'residency', *extra])


def test_factorial_design():
    rows = [p.policy_values(64, name) for name in p.RESIDENCY]
    varying = {key.name for key in rows[0] if len({row[key] for row in rows}) > 1}
    assert varying == {'mthp_split_enable', 'mthp_collapse_orders'}
    assert {(row[p.D/'mthp_split_enable'], row[p.D/'mthp_collapse_orders'])
            for row in rows} == {(0, 0), (0, 20), (1, 0), (1, 20)}
    assert all(row[p.D/'mthp_pebs_enable'] == row[p.D/'joint_ctl_enable'] == 1 for row in rows)
    assert all(row[p.D/'mthp_age_split_enable'] == row[p.D/'mthp_recheck_enable'] == 0
               for row in rows)
    assert all(p.policy_values(4, name) == p.policy_values(4, 'sample') for name in p.RESIDENCY)
    for origin, changed, knob in [
        ('plan2', 'plan2-ac', 'joint_anon_cap_enable'),
        ('plan2-ac', 'plan2-coldro', 'joint_cold_ro_swapcache'),
        ('plan2-coldro', 'sample', 'mthp_pebs_enable'),
        ('split', 'split-no-pebs', 'mthp_pebs_enable'),
        ('both', 'both-age', 'mthp_age_split_enable'),
        ('both', 'both-recheck', 'mthp_recheck_enable'),
        ('hermit-sc', 'cache-pc3', 'page-cluster'),
        ('cache-pc3', 'static', 'bypass_swapcache'),
    ]:
        a, b = p.policy_values(64, origin), p.policy_values(64, changed)
        assert [path.name for path in a if a[path] != b[path]] == [knob]


def test_matched_blocks(tmp_path):
    args = args_for(tmp_path, '--max-pages', '4', '64', '2048')
    cells = p.plan(args)
    assert cells == p.plan(args)
    assert len(cells) == 2 * 3 * 2 * 4
    for i in range(0, len(cells), 4):
        block = cells[i:i+4]
        assert len({(c.app, c.rep, c.kb) for c in block}) == 1
        assert {c.policy for c in block} == set(p.RESIDENCY)
    args.seed += 1
    assert p.plan(args) != cells
    args.age_split = 1
    with pytest.raises(ValueError):
        p.plan(args)


@pytest.fixture
def host(tmp_path, monkeypatch):
    # Provide a local, file-backed model of the controls used in this test.
    d, t = tmp_path/'knobs', tmp_path/'thp'
    d.mkdir()
    t.mkdir()
    monkeypatch.setattr(p, 'D', d)
    monkeypatch.setattr(p, 'T', t)
    monkeypatch.setattr(p, 'PC', tmp_path/'page-cluster')
    monkeypatch.setattr(p, 'MGLRU', tmp_path/'mglru')
    p.put(p.MGLRU, 1)
    for path, val in p.policy_values(64, 'full-all').items():
        p.put(path, val)
    p.put(t/'enabled', 'never')
    p.put(d/'remote_order_mask', '0x1')
    p.put(d/'mthp_pebs_load_period', 5003)
    (d/'effective_order_mask').symlink_to(d/'remote_order_mask')
    return tmp_path


def test_budget_reuse_and_activation(host):
    out = host/'runs'
    args = args_for(out, '--max-pages', '64', '2048')
    seen = []
    initial = {path: p.setting(path) for path in p.D.iterdir()}

    def run(opts, c, limit, record):
        seen.append((c, limit))
        if not c.rep:
            assert limit is None and c.kb == 4 and c.policy == 'static'
            memory = 4096 * (11 if c.app == 'rocks' else 19)
            return dict(memory=memory, swap=0, events={})
        assert record['controls']['mthp_split_enable'] == '0'
        assert record['controls']['mthp_collapse_orders'] == '0'
        assert record['controls']['mthp_pebs_enable'] == '1'
        record['action'] = p.activate(c)
        assert limit == (5 if c.app == 'rocks' else 9) * 4096
        return {'sweep.csv': [dict(app=c.app, limit_bytes=limit)]}

    p.execute(args, run)
    assert len(seen) == 34
    assert [c.app for c, limit in seen if limit is None] == ['rocks', 'faiss']
    assert len((out/'runs.jsonl').read_text().splitlines()) == 34
    assert {path: p.setting(path) for path in p.D.iterdir()} == initial
    assert json.loads((out/'budgets.json').read_text()) == {'rocks': 20480, 'faiss': 36864}
    args = args_for(host/'reuse', '--budgets', str(out/'budgets.json'))
    seen.clear()
    p.execute(args, run)
    assert len(seen) == 16 and all(limit is not None for _, limit in seen)
    with pytest.raises(ValueError, match='empty directory'):
        p.execute(args, run)


def test_failure_restores_settings(host):
    def failed(*args):
        raise RuntimeError('calibration error')

    out = host/'error'
    with pytest.raises(RuntimeError, match='calibration error'):
        p.execute(args_for(out), failed)
    assert json.loads((out/'runs.jsonl').read_text())['status'] == 'failed'
    assert p.setting(p.D/'mthp_pebs_load_period') == '5003'
    assert p.setting(p.D/'mthp_pebs_enable') == '1'
    assert p.setting(p.D/'mthp_split_enable') == '1'


def test_invalid_budget_and_readback(host):
    for val in (0, -4096, 100, True, 4096.0):
        with pytest.raises(ValueError):
            p.apply_budget(host, val)
    for swap, oom in [(1, 0), (0, 1)]:
        with pytest.raises(RuntimeError):
            p.calibrated_bytes(dict(memory=16384, swap=swap, events={'oom': oom}), .5)
    p.apply_budget(host, 8192)
    assert p.setting(host/'memory.max') == '8192'
    with pytest.raises(RuntimeError, match='expected'):
        p.check_settings({p.PC: 0})


@pytest.mark.parametrize('script,extra', [
    ('sweep_all.py', ['--apps', 'faiss']),
    ('run_breakdown.py', ['--apps', 'silo']),
    ('run_memcached_sweep.py', []),
    ('run_k1_k2.py', ['--bench', 'unused', '--mode', 'k1', '--configs',
                      *[f'{n}:64:{n}' for n in p.RESIDENCY]]),
])
def test_dry_run_no_host_access(tmp_path, script, extra):
    path = tmp_path/'out'
    result = subprocess.check_output(
        [sys.executable, str(HERE/script), '--design', 'residency', '--dry-run',
         '--repeats', '1', '--output', str(path), *extra], text=True)
    cells = json.loads(result)['plan']
    assert not path.exists()
    assert cells[0]['policy'] == 'static' and cells[0]['rep'] == 0
    assert {c['policy'] for c in cells[1:]} == set(p.RESIDENCY)
    assert all(c['kb'] == 64 for c in cells[1:])


def test_k1_boundaries(monkeypatch):
    calls = []
    monkeypatch.setattr(k, 'snapshot', lambda cg: {})
    monkeypatch.setattr(k, 'wait_marker', lambda proc, log, marker, **kw: calls.append(marker))
    monkeypatch.setattr(k, 'set_max_order_only', lambda kb: calls.append(kb))

    class Process:
        def send_signal(self, sig):
            calls.append('resume')

    for point in (4, 64):
        calls.clear()
        k.k1_boundary(Process(), None, 'PHASE1_DONE', point, {}, None)
        k.k1_boundary(Process(), None, 'PHASE2_DONE', 64, {}, None)
        assert calls == ['PHASE1_DONE', point, 'resume', 'PHASE2_DONE', 64, 'resume']


def test_evidence_keeps_reclaim_split_eligible(tmp_path):
    args = args_for(tmp_path, '--design', 'evidence')
    cells = p.plan(args)
    assert {c.policy for c in cells} == set(p.EVIDENCE)
    expected = p.common_settings(args)
    assert expected[p.D/'mthp_split_min_samples'] == 0
    assert expected[p.D/'mthp_split_min_order'] == 2
    rows = [p.policy_values(64, name) for name in p.EVIDENCE]
    varying = {key.name for key in rows[0] if len({row[key] for row in rows}) > 1}
    assert varying == {'mthp_split_enable', 'mthp_pebs_enable'}
    args.max_pages = [2048]
    with pytest.raises(ValueError):
        p.plan(args)


def test_pagemap_counts_preserve_address_identity():
    # Keep occupancy constant but exchange two sparse targets in bank zero.
    old = bytes([1, 2] + [1] * 14 + [2] * 16)
    now = bytes([2, 1] + [1] * 14 + [2] * 15 + [1])
    counts = sweep.page_counts(now, old)
    assert counts['bank0']['target_in'] == counts['bank0']['target_out'] == 1
    assert counts['bank0']['other_swapped'] == 14
    assert counts['bank1']['target_present'] == 2
    assert counts['bank1']['other_out'] == 1
    assert 'target_in' not in sweep.page_counts(old, None)['bank0']


def test_bad_budget_file_stops_before_host_access(tmp_path):
    budgets = tmp_path/'bad.json'
    budgets.write_text('{"rocks": 4097, "faiss": 8192}')
    with pytest.raises(ValueError):
        p.execute(args_for(tmp_path/'out', '--budgets', str(budgets)), None)
    assert not (tmp_path/'out').exists()
