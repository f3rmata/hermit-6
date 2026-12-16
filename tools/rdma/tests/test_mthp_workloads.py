"""Local workload checks. No RDMA devices or privileged controls required."""
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from types import SimpleNamespace

import pytest

RDMA = Path(__file__).resolve().parents[1]
HERE = RDMA / 'tests/mthp'
sys.path[:0] = [str(HERE), str(RDMA)]
try:
    import protocol as p
    import redis_bench
    import run_k1_k2 as k
    import run_memcached_sweep as mc
    import sweep_all as sweep
finally:
    del sys.path[:2]


def test_silo_options():
    parser = sweep.build_arg_parser()
    base = ['--output', 'unused']
    args = parser.parse_args(base)
    assert (args.silo_mix, args.silo_sec) == ('80,20,0,0', 20)
    for mix in ('50,50,0,0', '5,0,0,95', '0,0,100,0'):
        assert parser.parse_args(base + ['--silo-mix', mix]).silo_mix == mix
    for mix in ('0,20,0,0', '0,100', '100,-1,1,0'):
        with pytest.raises(SystemExit):
            parser.parse_args(base + ['--silo-mix', mix])


def test_phase_budget(tmp_path, monkeypatch):
    from contextlib import nullcontext
    args = sweep.build_arg_parser().parse_args([
        '--output', str(tmp_path/'out'), '--apps', 'phase', '--phase-bin', 'phase',
        '--repeats', '1', '--policies', 'static', '--max-pages', '4'])
    monkeypatch.setattr(p, 'configured', lambda args: nullcontext({}))
    monkeypatch.setattr(p, 'prepare', lambda *args: {})

    def run(args, cell, limit, record):
        if limit is None:
            return dict(memory=513 << 20, swap=0, events={})
        assert limit == 128 << 20
        return {}

    p.execute(args, run)
    assert json.loads((args.output/'run_meta.json').read_text())['phase_bank_bytes'] == 256 << 20
    args.budgets = tmp_path/'budget'
    args.budgets.write_text(json.dumps({'phase': 256 << 20}))
    with pytest.raises(ValueError, match='bank'):
        p.execute(args, run)


def test_phase_native(tmp_path):
    binary = tmp_path/'phase'
    subprocess.run(['cc', '-O2', '-Wall', '-Wextra', '-Werror', HERE/'phase.c', '-o', binary],
                   check=True)
    assert subprocess.run([binary], env=dict(os.environ, PHASE_SPARSE_OFFSET='15')).returncode == 2
    for staged in (False, True):
        cmd = [binary, 'dsd-new', '65536'] if staged else [binary]
        env = dict(os.environ, PHASE_SPARSE_OFFSET='7', PHASE_WRITE_PCT='100' if staged else '0')
        with subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, text=True) as proc:
            try:
                ready = proc.stdout.readline()
                assert ready.startswith('READY ')
                if staged:
                    assert 'sparse_offset=7' in ready
                for i in range(3):
                    if staged or not i:
                        proc.send_signal(signal.SIGUSR2)
                    if staged:
                        assert proc.stdout.readline().strip() == f'WRITES index={i} count=65536'
                    line = proc.stdout.readline()
                    assert line.startswith(f'STAGE{i} ' if staged else f'PHASE index={i} ')
                    assert 'checksum_errors=0' in line
                done = proc.stdout.readline()
                assert 'ops=131072 ' in done if staged else 'ops=3145728 ' in done
                proc.send_signal(signal.SIGUSR2)
                assert proc.wait(timeout=5) == 0
            finally:
                if proc.poll() is None:
                    proc.kill()
    state = sweep.page_counts(bytes([1]*7 + [2, 2] + [1]*23), None, 7)
    assert state['bank0']['target_present'] == 2


def test_order_and_op_totals():
    d = dict(split0=1, split3=2, split9=3, merge8=5, split_pmd_splits=7,
             read_bytes=100, write_bytes=200, read_wrs=10, write_wrs=5)
    assert p.order_total(d, 'split') == 6 and p.order_total(d, 'merge') == 5
    assert p.per_op(d, 10) == dict(ops=10, bytes_per_op=30, wrs_per_op=1.5)
    assert mc.MALLOC_ENV == k.MALLOC_ENV == sweep.MALLOC_ENV == p.MALLOC_ENV


def test_swap_devices(tmp_path, monkeypatch):
    swaps = tmp_path/'swaps'
    monkeypatch.setattr(sweep, 'SDB6', tmp_path/'old')
    sweep.SDB6.write_text('0 0 0 0 0 0 99')
    assert sweep.read_sdb6_writes(swaps, tmp_path) == 99
    swaps.write_text('Filename Type Size Used Priority\n')
    assert sweep.read_sdb6_writes(swaps, tmp_path) == 0
    for i, dev in enumerate(('nvme1n1p2', 'dm-0'), 1):
        (tmp_path/dev).mkdir()
        (tmp_path/dev/'stat').write_text(f'0 0 0 0 0 0 {i}')
        with swaps.open('a') as f:
            print('/dev/' + dev, 'partition 10 0 1', file=f)
    assert sweep.read_sdb6_writes(swaps, tmp_path) == 3
    (tmp_path/'dm-0/stat').unlink()
    with pytest.raises(FileNotFoundError):
        sweep.read_sdb6_writes(swaps, tmp_path)


@pytest.mark.parametrize('busy', [False, True])
@pytest.mark.parametrize('read', [True, False])
def test_pressure_wait(monkeypatch, busy, read):
    vals = iter(range(50) if busy else [0, 1, 1, 2, 2, 2])
    monkeypatch.setattr(sweep, 'WR', SimpleNamespace(read_text=lambda: f'0 0 0 0 {next(vals)}' if read else f'0 0 0 {next(vals)} 0'))
    monkeypatch.setattr(sweep, 'apply_budget', lambda *a: None)
    monkeypatch.setattr(sweep, 'snapshot', lambda cg: dict(events={}, memory=3 << 19))
    clock = iter(i/5 for i in range(50))
    monkeypatch.setattr(sweep, 'time', SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda s: None))
    record = {}
    if busy:
        with pytest.raises(TimeoutError):
            sweep.pressure(None, {}, 4096, record, timeout=5)
        assert record['pressure_wait_sec'] == 5
    else:
        sweep.pressure(None, {}, 4096, record)
        assert record['pressure_wait_sec'] == 1
        assert record['pressure_memory_mib'] == 1.5


def test_stage_stats():
    labels = ('before', 'PHASE1_DONE_state', 'PHASE1_DONE_resume', 'PHASE2_DONE_state',
              'PHASE2_DONE_resume', 'after')
    record = {label: dict(stats=dict(read_bytes=i << 20, write_bytes=i << 19, read_wrs=i,
                                    write_wrs=2*i, rd_bytes_o0=i << 18, rd_bytes_o9=i << 19,
                                    split7=i)) for label, i in zip(labels, [0, 1, 5, 7, 15, 18])}
    fields = k.stage_stats(record)
    assert len(fields) == 21
    for n, prefix in enumerate(('s1', 'pt', 's2'), 1):
        assert [fields[prefix + '_' + name] for name in
                ('read_mib', 'write_mib', 'read_wrs', 'write_wrs', 'rd_mib_o0', 'rd_mib_o9',
                 'splits')] == [n, n/2, n, 2*n, n/4, n/2, n]


def test_memcached_loader(monkeypatch):
    keys = list(mc.shuffled_keys(3200, 42))
    assert sorted(keys) == list(range(1, 3201))
    assert keys == list(mc.shuffled_keys(3200, 42))
    for i in range(0, len(keys), 128):
        assert 60 <= sum(800 <= k < 2400 for k in keys[i:i+128]) <= 68
    sent = []

    class Conn(io.BytesIO):
        def sendall(self, data):
            sent.append(data)

        def makefile(self, mode):
            return io.BytesIO(b'STORED\r\n' * 131)

    monkeypatch.setattr(mc.socket, 'create_connection', lambda *a, **kw: Conn())
    mc.load_keys(SimpleNamespace(keys=131, seed=42, data_size=3, port=1))
    assert len(sent) == 2
    assert b''.join(sent).count(b' 0 0 3\r\nxxx\r\n') == 131


@pytest.mark.parametrize('suffix', ['', '/sec'])
def test_memtier_validation(tmp_path, suffix):
    path = tmp_path/'mem.json'
    gets = {'Hits'+suffix: 42, 'Misses'+suffix: 0, 'Average Latency': 0.1}
    data = {'ALL STATS': {'Totals': {'Ops/sec': 45}, 'Gets': gets}}
    path.write_text(json.dumps(data))
    assert mc.parse_memtier_json(path) == (45, 0, 100)
    gets['Misses'+suffix] = 1
    path.write_text(json.dumps(data))
    with pytest.raises(RuntimeError):
        mc.parse_memtier_json(path)
    initial = dict(get_hits=10, cmd_set=5, get_misses=0, evictions=0)
    assert mc.check_stats(initial, dict(initial, get_hits=52, cmd_set=8)) == 45
    for key in ('evictions', 'get_misses'):
        with pytest.raises(RuntimeError, match=key):
            mc.check_stats(initial, dict(initial, **{key: 1}))


def test_redis_swapped_values():
    data = {}
    client = SimpleNamespace(send_command=lambda cmd, k, v: data.update({k: v}),
                             read_response=lambda: None,
                             execute=lambda cmd, k, *a: data[k][:int(a[1])+1] if a else data[k])
    keys = ['redis:00000001', 'redis:00000002']
    template = b'x'*100
    redis_bench.load_dataset(client, keys, template)
    for chunk in (0, 32):
        assert redis_bench.scan_dataset(client, keys, template, True, chunk)[1] == 0
    a, b = keys
    data[a], data[b] = data[b], data[a]
    for chunk in (0, 32):
        assert redis_bench.scan_dataset(client, keys, template, True, chunk)[1] == 2
    assert redis_bench.scan_dataset(client, keys, template, False)[1] == 0
    assert 'madvise_hugepage(' not in (RDMA/'xgboost_train.py').read_text()


def test_native_histogram_and_mixed_workers(tmp_path):
    """Compile the production loops against an in-memory iterator."""
    source = (RDMA/'rocksdb_phase_bench.cc').read_text()
    assert 'double p12_sec = s1 + pt;' in source and 'double work = p12_sec + s2;' in source
    includes = '\n'.join(line for line in source.splitlines()
                         if line.startswith('#include') and 'rocksdb/' not in line)
    loops = source[source.index('static void pin_thread'):source.index('static int run_bench')]
    patch = (RDMA/'silo-hermit.patch').read_text()
    assert 'commit_latencies.add_ns' in patch and 'commit_latencies.push_back' not in patch
    records = patch[patch.index('+static string &fill_record'):patch.index(' class ycsb_worker')]
    records = '\n'.join(line[1:] for line in records.splitlines())
    code = includes + r"""
#include <cassert>
using namespace std;
using Clock = chrono::steady_clock;
#define ALWAYS_ASSERT(test) do { if (!(test)) throw 1; } while(0)
static const size_t YCSBRecordSize = 1024;
struct ReadOptions {};
struct Slice {
  const char *data_;
  size_t size_;
  const char *data() { return data_; }
  size_t size() { return size_; }
  Slice(const char *d, size_t n) : data_(d), size_(n) {}
};
struct Iterator {
  uint64_t word;
  void Seek(Slice key) { memcpy(&word, key.data(), 8); }
  bool Valid() { return true; }
  Slice key() { return Slice((char *)&word, 8); }
  Slice value() { return Slice((char *)&word, 1024); }
  void Next() { word = htobe64(be64toh(word) + 1); }
};
struct DB { Iterator *NewIterator(ReadOptions) { return new Iterator; } };
""" + records + '\n' + loops + r"""
int main() {
  for (int tag = 0; tag < 3; ++tag) {
    string value;
    fill_record(value, 123, tag);
    check_record(value, 123);
    try { check_record(value, 124); assert(false); } catch (int) {}
    value.back() ^= 1;
    try { check_record(value, 123); assert(false); } catch (int) {}
  }
  tier1::LatencyHistogram a, b;
  assert(sizeof(a) < 9000);
  for (int i = 1; i <= 100; ++i) (i < 50 ? a : b).add_ns(i * 1000);
  a.merge(b);
  assert(a.count == 100 && a.percentile_us(95) >= 95 && a.percentile_us(95) < 98);
  assert(a.percentile_us(99) >= 99 && a.percentile_us(99) < 103);
  DB db;
  atomic<size_t> errors{0};
  for (bool slow_point : {true, false}) {
    size_t keys = 0, passes = slow_point ? 1 : 50000, ops = slow_point ? 50000 : 2;
    MixedRun mix(4);
    double pt, scan, p99;
    thread t([&]{pt = run_point_phase(&db, {}, 2, 0, 32, ops, 1, -1, errors, p99, &mix);});
    scan = run_scan_phase(&db, {}, 2, 32, 96, passes, -1, errors, keys, &mix);
    t.join();
    assert(!errors && !mix.remaining && pt > 0 && scan > 0 && p99 > 0);
    assert(mix.point.completed >= ops && keys >= 64 * passes);
    assert(mix.point.completed > ops || keys > 64 * passes);
    assert(mix.overlap() > 0 && mix.overlap() <= 1);
  }
}
"""
    binary = tmp_path/'mixed'
    subprocess.run(['g++', '-std=c++17', '-O2', '-Wall', '-Wextra', '-Werror', '-pthread',
                    '-I', RDMA, '-x', 'c++', '-', '-o', binary], input=code, text=True, check=True)
    subprocess.run([binary], check=True, timeout=10)


@pytest.mark.parametrize('warmup', [0, 5])
def test_memcached_window(tmp_path, monkeypatch, warmup):
    args = SimpleNamespace(output=tmp_path, user='test', server_cpus='0-7', memcached_bin='mc',
                           port=11211, server_threads=8, mem_mb=32, membind=1, keys=100,
                           design='system', warmup_sec=warmup, test_sec=20, breakdown=False)
    calls = []
    server = dict(evictions=0, curr_items=100, get_hits=0, get_misses=0, cmd_set=100)

    def launch(cmd, **kwargs):
        assert cmd[:2] == ['numactl', '--membind=1']
        assert all(kwargs['env'][k] == v for k, v in p.MALLOC_ENV.items())
        return SimpleNamespace(poll=lambda: None, terminate=lambda: None, wait=lambda timeout: 0)

    def client(args, seconds, output):
        calls.append(seconds)
        server['get_hits'] += 19 * seconds
        server['cmd_set'] += seconds
        output.write_text(json.dumps({'ALL STATS': {'Gets': {'Hits': 19*seconds, 'Misses': 0},
                                                    'Totals': {'Ops/sec': 20}}}))

    def snapshot(cg):
        calls.append('snapshot')
        return dict(stats=dict(read_bytes=server['get_hits'], write_bytes=server['cmd_set'],
                               read_wrs=server['get_hits'], write_wrs=server['cmd_set']),
                    memory=4096, swap=0, events={})

    monkeypatch.setattr(mc, 'CG', tmp_path)
    monkeypatch.setattr(mc.pwd, 'getpwnam', lambda user: None)
    monkeypatch.setattr(mc.subprocess, 'Popen', launch)
    monkeypatch.setattr(mc, 'wait_port', lambda *a, **kw: True)
    monkeypatch.setattr(mc, 'load_keys', lambda args: None)
    monkeypatch.setattr(mc, 'pressure', lambda *a: calls.append('pressure'))
    monkeypatch.setattr(mc, 'stats', lambda port: server.copy())
    monkeypatch.setattr(mc, 'snapshot', snapshot)
    monkeypatch.setattr(mc, 'run_client', client)
    row = mc.run_one(args, p.Cell('memcached', 64, 'static', 1), 4096, {})['sweep.csv'][0]
    assert calls == ['snapshot', 'pressure', *([5] if warmup else []), 'snapshot', 20, 'snapshot']
    assert row['ops'] == 400 and row['bytes_per_op'] == row['wrs_per_op'] == 1
