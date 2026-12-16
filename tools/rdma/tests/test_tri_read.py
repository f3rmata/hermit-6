"""Verify the RDMA parameter bounds, batching and the tri_read workload."""
import importlib.util
import json
from pathlib import Path
import subprocess
import pytest

ROOT = Path(__file__).resolve().parents[3]
BENCH = ROOT / "tools/rdma/bench"
CLIENT = ROOT / "remoteswap/client"
spec = importlib.util.spec_from_file_location("tri_read", BENCH / "tri_read.py")
tri = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tri)


def test_matrix():
    assert tri.SETTINGS["coalesce_stride_min_run"] == 17
    assert tri.SETTINGS["coalesce_stride_max_gap"] == 16
    jobs = list(tri.plan(20261215, 5))
    assert len(jobs) == 55
    for r in range(5):
        cells = {cell for rep, _, cell in jobs if rep == r}
        assert len(cells) == 11
        assert {("extent", o, 0) for o in (0, 2, 4)} <= cells
        assert {("extent", 4, o) for o in (0, 2, 4)} <= cells
        assert {(layout, 4, o) for layout in ("indexed", "stripes") for o in (0, 4)} <= cells


def test_batch_and_direct_counts():
    def snap(x, y):
        return {"wr_stats": f"""order write_wrs read_wrs write_bytes read_bytes
4 0 {x} 0 {x * 65536}
pages batch_write_wrs batch_read_wrs batch_write_bytes batch_read_bytes
4 0 {y} 0 {y * 16384}"""}
    assert tri.delta(snap(7, 12), snap(10, 14)) == {"read_direct_16": 3, "read_batch_4": 2}


def test_mapped_order_cap():
    def snap(d, c, s):
        return {"swapin_order_stats": f"order direct coalesced swapcache\n4 {d} {c} {s}\n"}
    start = snap(7, 2, 1)
    assert tri.mappings(start, snap(8, 4, 1), 4) == {"direct_16": 1, "coalesced_16": 2}
    assert tri.mappings(start, snap(7, 2, 2), 0) == {"swapcache_16": 1}
    with pytest.raises(RuntimeError):
        tri.mappings(start, snap(7, 3, 1), 2)


def test_offline_pairs(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(BENCH))
    import summarize_tri_read as summary

    def snap(w, r):
        return dict(stat="0 " * 11, order_stats="order errors\n0 0",
                    va_reserve_stats="pages_handed 0",
                    wr_stats=f"order w r wb rb\n4 {w} {r} {w*65536} {r*65536}",
                    swapin_order_stats=f"order direct coalesced swapcache\n4 {r} 0 0")

    data = {}
    cell = ("extent", 4, 4)
    (tmp_path/"stderr").write_text("swapped=8192/8192\n")
    for i, (a, b) in enumerate([(100, 50), (200, 100), (500, 500), (800, 900)], 1):
        for d, t in ((1, a), (8, b)):
            row = dict(layout="extent", depth=d, local=4, wr=4, reserved_pages_used=0,
                       knobs=dict(read_depth=str(d), swapin_max_order="4", read_wr_order="4",
                                  effective_order_mask="0x15", va_reserve_mode="0",
                                  coalesce_stride_min_run="17", coalesce_stride_max_gap="16"),
                       before=snap(0, 0), SWAPPED=snap(512, 0), SCANNED=snap(512, 512),
                       p50_ns=t, p99_ns=t, window_ns=[t]*512, elapsed_ns=t*512,
                       checksum=13056277189696331776, read={"read_direct_16": 512},
                       write={"write_direct_16": 512}, mapped={"direct_16": 512})
            (tmp_path/"raw.json").write_text(json.dumps(row))
            data[i, d, cell] = summary.read_run(tmp_path, cell, d)
    data[3, 1, cell]["layout_ok"] = False
    result, = summary.compare(data)
    assert result["layout_ok_pairs"] == 3
    assert result["p50_us_reduction_pct"] == 25
    assert result["p50_us_d8_faster_pairs"] == 2
    row["SCANNED"] = snap(512, 511)
    (tmp_path/"raw.json").write_text(json.dumps(row))
    with pytest.raises(RuntimeError):
        summary.read_run(tmp_path, cell, 8)


def test_tri_binary(tmp_path):
    path = tmp_path / "tri_read"
    subprocess.run(["cc", "-O2", "-Wall", "-Wextra", "-Werror", BENCH/"tri_read.c",
                    "-o", path], check=True)
    obj = json.loads(subprocess.check_output([path, "selftest"]))
    assert len(obj["window_ns"]) == 512
    assert obj["checksum"] == sum(((i * 512 + 1) * 0x9e3779b97f4a7c15)
                                   for i in range(8192)) % 2**64


def test_read_parameters_and_sg(tmp_path):
    rdma = (CLIENT / "rswap_rdma.c").read_text()
    ops = (CLIENT / "rswap_rdma_ops.c").read_text()
    assert "IB_QP_MAX_QP_RD_ATOMIC" in rdma and "attr.max_rd_atomic" in rdma
    assert "static unsigned int read_depth = 1;" in rdma
    assert "static unsigned int read_wr_order = PMD_ORDER;" in ops
    body = ops[ops.index("static int rswap_backend_submit_batch("):]
    limits = body[body.index("limit = min_t"):body.index("for (i = 0; i < batch->nr;")]
    code = r"""
#include <stdlib.h>
#include <assert.h>
#include <errno.h>
#define PMD_ORDER 9
#define HERMIT_BATCH_MAX 16
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x,v) ((x)=(v))
#define min(x,y) ((x)<(y)?(x):(y))
#define min_t(t,x,y) min((t)(x),(t)(y))
#define clamp_t(t,x,l,h) min_t(t,((x)<(l)?(l):(x)),h)
#define is_power_of_2(x) ((x) && !((x)&((x)-1)))
struct kernel_param { unsigned *arg; };
static int kstrtouint(const char *s, int base, unsigned *n) {
    char *end;
    *n = strtoul(s, &end, base);
    return !*s || *end;
}
"""
    for src, name in ((rdma, "set_read_depth"), (ops, "set_read_wr_order")):
        start = src.index("static int " + name)
        code += src[start:src.index("\n}", start) + 2] + "\n"
    code += r"""
static unsigned sg(unsigned write, unsigned read_wr_order, unsigned max_order) {
    struct {unsigned write;} b = {write}, *batch = &b;
    struct {unsigned max_send_sge;} q = {16};
    struct {typeof(q) *queue;} c = {&q}, *ctx = &c;
    struct {struct {unsigned max_sge_rd;} attrs;} dev = {{8}};
    struct {typeof(dev) *dev;} rd = {&dev};
    struct {typeof(rd) *rdma_dev;} rdma_session_global = {&rd};
    unsigned limit;
""" + limits + r"""
    return limit;
}
int main(void) {
    unsigned v = 1;
    struct kernel_param kp = {&v};
    assert(!set_read_depth("8", &kp) && v == 8);
    assert(set_read_depth("0", &kp) && set_read_depth("3", &kp));
    assert(set_read_depth("16", &kp) && v == 8);
    assert(!set_read_wr_order("0", &kp) && v == 0);
    assert(set_read_wr_order("1", &kp) && set_read_wr_order("10", &kp) && !v);
    assert(!set_read_wr_order("9", &kp) && v == 9);
    assert(sg(0,0,9)==1 && sg(0,2,9)==4 && sg(0,9,9)==8);
    assert(sg(1,0,9)==16 && sg(0,4,2)==4);
}
"""
    exe = tmp_path / "limits"
    subprocess.run(["cc", "-std=gnu11", "-Wall", "-Werror", "-o", exe, "-xc", "-"],
                   text=True, input=code, check=True)
    subprocess.run([exe], check=True)
