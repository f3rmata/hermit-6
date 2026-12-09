#!/usr/bin/env python3
"""Generate a 14-slide plain, unstyled academic presentation (no template, no decoration, default matplotlib)."""
import csv
import os
import statistics
from pathlib import Path

os.environ.setdefault("MPLCONFIGDIR", "/tmp/mpl-hermit-deck")

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyArrowPatch, FancyBboxPatch
import numpy as np

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Inches, Pt

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs" / "pebs"
OUT_DIR = ROOT / "artifacts"
IMG_DIR = Path("/tmp/hermit-deck-figs-plain")
OUT_PPTX = OUT_DIR / "hermit-mthp-minimal-report-20261207.pptx"

C_BLACK = RGBColor(0x00, 0x00, 0x00)
C_TEXT = RGBColor(0x1F, 0x1F, 0x1F)
C_GRAY = RGBColor(0x55, 0x55, 0x55)
C_WHITE = RGBColor(0xFF, 0xFF, 0xFF)
C_TBL_HDR = RGBColor(0xEB, 0xEB, 0xEB)

FONT_PPT = "Microsoft YaHei"


def setup_mpl_default():
    plt.style.use("default")
    plt.rcParams["font.sans-serif"] = ["Noto Sans CJK SC", "Microsoft YaHei", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False


def make_fig1_dilemma(out_path: Path):
    rows = list(csv.DictReader(open(DOCS / "mthp-maxorder-sweep-20261205/sweep.csv")))
    sizes = [4, 16, 32, 64, 128, 256, 512, 1024, 2048]
    labels = ["4K", "16K", "32K", "64K", "128K", "256K", "512K", "1M", "2M"]
    apps = [
        ("seq", "顺序扫描 (Seq-Scan)", "o"),
        ("rocks", "RocksDB (Zipf 点查/短扫)", "s"),
        ("silo", "Silo (内存数据库)", "^"),
        ("faiss", "FAISS (向量检索)", "D"),
    ]
    fig, ax = plt.subplots(figsize=(6.4, 4.3), dpi=250)
    x = np.arange(len(sizes))
    for app, name, mk in apps:
        vals = {int(r["max_kb"]): float(r["rate"]) for r in rows if r["app"] == app and r["policy"] == "static"}
        base = vals[4]
        y = [vals[s] / base for s in sizes]
        ax.plot(x, y, marker=mk, label=name)
    ax.axhline(1.0, linestyle="--", linewidth=1.0, color="gray")
    ax.set_xticks(x)
    ax.set_xticklabels(labels)
    ax.set_yscale("log")
    ax.set_yticks([0.4, 0.7, 1.0, 2.0, 5.0, 10.0])
    ax.get_yaxis().set_major_formatter(plt.FuncFormatter(lambda v, _: f"{v:g}x"))
    ax.set_xlabel("静态最大允许页尺寸")
    ax.set_ylabel("相对静态 4 KiB 吞吐倍率 (对数坐标)")
    ax.set_title("50% 本地内存下静态 mTHP 吞吐变化")
    ax.legend(loc="upper left", fontsize=8.5)
    fig.tight_layout()
    fig.savefig(out_path)
    plt.close(fig)


def make_fig2_rdma_ab(out_path: Path):
    rows = list(csv.DictReader(open(DOCS / "mthp-p3p4-20261207/rdma-ab.csv")))
    xs, ys = [], []
    for r in rows:
        sec = float(r["run_sec"])
        wrs = int(r["read_wrs"]) + int(r["write_wrs"])
        kib = (float(r["read_mib"]) + float(r["write_mib"])) * 1024.0
        xs.append(kib / wrs)
        ys.append(sec * 1e6 / wrs)
    mx, my = statistics.mean(xs), statistics.mean(ys)
    beta = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sum((x - mx) ** 2 for x in xs)
    alpha = my - beta * mx

    fig, ax = plt.subplots(figsize=(6.0, 4.1), dpi=250)
    ax.scatter(xs, ys, label="实测值 (4 KiB - 2 MiB 静态顺序扫描)")
    xf = np.linspace(0, 2100, 100)
    ax.plot(xf, alpha + beta * xf, label=f"线性拟合: {alpha:.2f} + {beta:.4f}*s (R^2=0.9978)")
    ax.axvline(alpha / beta, linestyle="--", label=f"半带宽临界粒度 s* = {alpha/beta:.1f} KiB")
    ax.set_xlabel("平均单次 RDMA 请求传输大小 s (KiB)")
    ax.set_ylabel("单次 RDMA 请求耗时 (us)")
    ax.set_title("RDMA 传输粒度与单请求耗时线性关系")
    ax.legend(loc="lower right", fontsize=8.5)
    fig.tight_layout()
    fig.savefig(out_path)
    plt.close(fig)


def make_fig3_mechanisms(out_path: Path):
    fig, axes = plt.subplots(1, 3, figsize=(8.2, 3.7), dpi=250)

    ax = axes[0]
    vals = [1680.6, 1372.2, 1638.8, 1607.3]
    bars = ax.bar(["静态\n2 MiB", "无流预测\n换入控制", "加线程\n流预测", "全生命周期\n+50ms窗口"], vals, width=0.55)
    for b, v in zip(bars, vals):
        ax.text(b.get_x() + b.get_width() / 2, v + 30, f"{v:.0f}k", ha="center", va="bottom", fontsize=8)
    ax.set_title("顺序扫描 2 MiB (kops/s)")
    ax.set_ylim(0, 1980)
    ax.tick_params(axis="x", labelsize=7.5)

    ax = axes[1]
    x = np.arange(2)
    w = 0.35
    b1 = ax.bar(x - w / 2, [130.7, 122.7], width=w, label="仅换入控制")
    b2 = ax.bar(x + w / 2, [145.1, 132.4], width=w, label="全生命周期控制")
    for b in list(b1) + list(b2):
        v = b.get_height()
        ax.text(b.get_x() + b.get_width() / 2, v + 2.5, f"{v:.1f}k", ha="center", va="bottom", fontsize=8)
    ax.set_xticks(x)
    ax.set_xticklabels(["512 KiB\n(+12.5%)", "2 MiB\n(+7.0%)"])
    ax.set_title("RocksDB (n=8, kops/s)")
    ax.set_ylim(0, 178)
    ax.legend(fontsize=7.5)

    ax = axes[2]
    vals = [214, 8]
    bars = ax.bar(["关闭\n碰撞检验", "开启\n碰撞检验"], vals, width=0.5)
    for b, v in zip(bars, vals):
        ax.text(b.get_x() + b.get_width() / 2, v + 5, f"{v}", ha="center", va="bottom", fontsize=8.5)
    ax.set_title("FAISS 2 MiB 误拆 PMD 数")
    ax.set_ylim(0, 255)

    fig.tight_layout()
    fig.savefig(out_path)
    plt.close(fig)


def make_fig4_phase_shift(out_path: Path):
    rows = list(csv.DictReader(open(DOCS / "mthp-k1k2-20261207/k1-n8.csv")))
    order = ["full-2m", "o4-4k", "s16", "s4", "s32", "s64", "s2048"]
    names = ["本文系统\n(2 MiB)", "阶段边界\n切 sysfs", "静态 16 KiB\n(最佳静态)",
             "静态\n4 KiB", "静态\n32 KiB", "静态\n64 KiB", "静态\n2 MiB"]
    by_lbl = {}
    for r in rows:
        by_lbl.setdefault(r["label"], []).append(r)

    s1_med, pt_med, p12_med, rdma_med = [], [], [], []
    for lbl in order:
        rs = by_lbl[lbl]
        s1_med.append(statistics.median(float(r["scan1_sec"]) for r in rs))
        pt_med.append(statistics.median(float(r["point_sec"]) for r in rs))
        p12_med.append(statistics.median(float(r["p12_sec"]) for r in rs))
        rdma_med.append(statistics.median((float(r["read_mib"]) + float(r["write_mib"])) / 1024.0 for r in rs))

    fig, ax = plt.subplots(figsize=(10.5, 4.1), dpi=250)
    x = np.arange(len(order))
    w = 0.55
    ax.bar(x, s1_med, width=w, label="阶段 1: 全库顺序扫描 (3 遍)")
    ax.bar(x, pt_med, bottom=s1_med, width=w, label="阶段 2: 单键 Zipf 点查 (200 万次)")
    base = p12_med[0]
    for i, (t, r_gib) in enumerate(zip(p12_med, rdma_med)):
        txt = f"{t:.2f}s\n({r_gib:.0f} GiB)" if i == 0 else f"{t:.2f}s ({t/base:.2f}x)\n{r_gib:.0f} GiB"
        ax.text(x[i], t + 0.3, txt, ha="center", va="bottom", fontsize=8.5)
    ax.set_xticks(x)
    ax.set_xticklabels(names, fontsize=9)
    ax.set_ylabel("两阶段总耗时 (秒，越低越好)")
    ax.set_title("单 RocksDB 实例阶段切换实验：8 轮随机配对中位数与 RDMA 总流量")
    ax.set_ylim(0, 22.5)
    ax.legend(loc="upper left", fontsize=9)
    fig.tight_layout()
    fig.savefig(out_path)
    plt.close(fig)


def make_fig5_ratios(out_path: Path):
    def load_med(path):
        by = {}
        for r in csv.DictReader(open(path)):
            by.setdefault(r["label"], []).append(float(r["p12_sec"]))
        return {k: statistics.median(v) for k, v in by.items()}

    m35 = load_med(DOCS / "mthp-p3p4-20261207/k1-r35.csv")
    m50 = load_med(DOCS / "mthp-k1k2-20261207/k1-n8.csv")
    m70 = load_med(DOCS / "mthp-p3p4-20261207/k1-r70.csv")

    fig, ax = plt.subplots(figsize=(6.6, 4.2), dpi=250)
    x = np.arange(3)
    w = 0.16
    cfgs = [
        ("full-2m", "本文系统 (2 MiB)"),
        ("o4-4k", "阶段边界切 sysfs"),
        ("s4", "静态 4 KiB"),
        ("s16", "静态 16 KiB"),
        ("s2048", "静态 2 MiB"),
    ]
    for idx, (k, name) in enumerate(cfgs):
        vals = [m35[k], m50[k], m70[k]]
        bars = ax.bar(x + (idx - 2) * w, vals, width=w, label=name)
        if k == "full-2m":
            for b, v in zip(bars, vals):
                ax.text(b.get_x() + b.get_width() / 2, v + 0.3, f"{v:.1f}s", ha="center", va="bottom", fontsize=8)
    ax.set_xticks(x)
    ax.set_xticklabels(["35% 本地内存", "50% 本地内存 (n=8)", "70% 本地内存"])
    ax.set_ylabel("两阶段总耗时 (秒，越低越好)")
    ax.set_title("不同本地内存配额比例下的阶段切换耗时")
    ax.set_ylim(0, 24.5)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(out_path)
    plt.close(fig)


def make_fig6_ablation(out_path: Path):
    rows = list(csv.DictReader(open(DOCS / "mthp-p3p4-20261207/p3-ablation.csv")))
    pols = [
        ("plan2", "仅换入控制"),
        ("plan2-ac", "+ 首次分配上限"),
        ("split-only", "+ 驻留拆分 (关小阶合并)"),
        ("full-all", "+ 16/64 KiB 后台合并"),
    ]
    fig, ax = plt.subplots(figsize=(6.4, 4.1), dpi=250)
    x = np.arange(2)
    w = 0.19
    for idx, (pol, name) in enumerate(pols):
        v512 = statistics.median(float(r["rate"]) / 1e3 for r in rows if int(r["max_kb"]) == 512 and r["policy"] == pol)
        v2m = statistics.median(float(r["rate"]) / 1e3 for r in rows if int(r["max_kb"]) == 2048 and r["policy"] == pol)
        bars = ax.bar(x + (idx - 1.5) * w, [v512, v2m], width=w, label=name)
        for b, v in zip(bars, [v512, v2m]):
            ax.text(b.get_x() + b.get_width() / 2, v + 2.0, f"{v:.1f}k", ha="center", va="bottom", fontsize=8)
    ax.set_xticks(x)
    ax.set_xticklabels(["RocksDB 512 KiB", "RocksDB 2 MiB"])
    ax.set_ylabel("吞吐 (kops/s，越高越好)")
    ax.set_title("正交机制消融对比 (n=3 中位数)")
    ax.set_ylim(0, 195)
    ax.legend(fontsize=8, loc="upper center", ncol=2)
    fig.tight_layout()
    fig.savefig(out_path)
    plt.close(fig)


def make_fig_sweep_throughput(out_path: Path):
    rows = list(csv.DictReader(open(DOCS / "mthp-full-breakdown-20261206/sweep-9orders.csv")))
    sizes = [4, 16, 32, 64, 128, 256, 512, 1024, 2048]
    labels = ["4K", "16K", "32K", "64K", "128K", "256K", "512K", "1M", "2M"]
    specs = [
        ("rocks", "RocksDB (kops/s, 越高越好)", "rate", 1e-3),
        ("silo", "Silo (ktxn/s, 越高越好)", "rate", 1e-3),
        ("faiss", "FAISS (QPS, 越高越好)", "rate", 1.0),
        ("gapbs-sssp", "GAPBS-SSSP (秒, 越低越好)", "run_sec", 1.0),
        ("gapbs-bc", "GAPBS-BC (秒, 越低越好)", "run_sec", 1.0),
        ("seq", "顺序扫描 (k pages/s, 越高越好)", "rate", 1e-3),
    ]
    pols = [("static", "静态 mTHP", "o"), ("plan2", "仅换入控制", "s"), ("full", "本文系统", "^")]
    fig, axes = plt.subplots(2, 3, figsize=(11.6, 4.45), dpi=250)
    x = np.arange(len(sizes))
    for ax, (app, title, col, scale) in zip(axes.flat, specs):
        for pol, name, mk in pols:
            vals = {}
            for s in sizes:
                arr = [float(r[col]) * scale for r in rows if r["app"] == app and r["policy"] == pol and int(r["max_kb"]) == s]
                if arr:
                    vals[s] = statistics.median(arr)
            ax.plot(x, [vals[s] for s in sizes], marker=mk, markersize=4.5, linewidth=1.5, label=name)
        ax.set_title(title, fontsize=9.5)
        ax.set_xticks(x)
        ax.set_xticklabels(labels, fontsize=7.5)
        ax.tick_params(axis="y", labelsize=8)
    handles, leg_labels = axes[0, 0].get_legend_handles_labels()
    fig.legend(handles, leg_labels, loc="upper center", ncol=3, fontsize=9, bbox_to_anchor=(0.5, 1.0))
    fig.tight_layout(rect=[0, 0, 1, 0.93])
    fig.savefig(out_path)
    plt.close(fig)


def make_fig_alloc_pagesize(out_path: Path):
    res_rows = list(csv.DictReader(open(DOCS / "assets/20261109-k20-matrix/resident-folios.csv")))
    fs_rows = list(csv.DictReader(open(DOCS / "assets/20261109-k20-matrix/folio-sizes.csv")))
    bins = [
        ("4K", {4}),
        ("16K-32K", {16, 32}),
        ("64K", {64}),
        ("128K", {128}),
        ("256K", {256}),
        ("512K", {512}),
        ("1M-2M", {1024, 2048}),
    ]

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.6, 4.2), dpi=250, gridspec_kw={"width_ratios": [1.35, 1.0]})

    # Left: Memcached allocated/mapped folio size distribution across max_page_kb
    max_list = [4, 16, 32, 64, 128, 256, 512, 1024, 2048]
    max_lbls = ["4K", "16K", "32K", "64K", "128K", "256K", "512K", "1M", "2M"]
    x1 = np.arange(len(max_list))
    bottom1 = np.zeros(len(max_list))
    for bname, bset in bins:
        pcts = []
        for mk in max_list:
            tot = sum(int(r["mapped_bytes"]) for r in res_rows
                      if r["case"] == "off" and r["stage"] == "loaded" and r["repeat"] == "1"
                      and int(r["max_page_kb"]) == mk and int(r["size_kib"]) > 0)
            part = sum(int(r["mapped_bytes"]) for r in res_rows
                       if r["case"] == "off" and r["stage"] == "loaded" and r["repeat"] == "1"
                       and int(r["max_page_kb"]) == mk and int(r["size_kib"]) in bset)
            pcts.append(100.0 * part / tot if tot else 0.0)
        ax1.bar(x1, pcts, bottom=bottom1, width=0.62, label=bname)
        bottom1 += np.array(pcts)
    ax1.set_xticks(x1)
    ax1.set_xticklabels(max_lbls, fontsize=8.5)
    ax1.set_ylabel("已分配驻留内存占比 (%)")
    ax1.set_xlabel("系统最大允许页尺寸")
    ax1.set_title("Memcached 加载后实际分配页面大小分布（受 1 MiB slab 边界约束）", fontsize=9.5)
    ax1.set_ylim(0, 105)

    # Right: Multi-app allocated page size distribution at max = 2 MiB
    apps_r = [
        ("gapbs-bfs", "GAPBS-BFS"),
        ("gapbs-pr", "GAPBS-PR"),
        ("redis", "Redis"),
        ("ycsb", "YCSB"),
        ("memcached", "Memcached"),
    ]
    x2 = np.arange(len(apps_r))
    bottom2 = np.zeros(len(apps_r))
    for bname, bset in bins:
        pcts = []
        for key, _ in apps_r:
            if key == "memcached":
                tot = sum(int(r["mapped_bytes"]) for r in res_rows
                          if r["case"] == "off" and r["stage"] == "loaded" and r["repeat"] == "1"
                          and int(r["max_page_kb"]) == 2048 and int(r["size_kib"]) > 0)
                part = sum(int(r["mapped_bytes"]) for r in res_rows
                           if r["case"] == "off" and r["stage"] == "loaded" and r["repeat"] == "1"
                           and int(r["max_page_kb"]) == 2048 and int(r["size_kib"]) in bset)
            else:
                tot = sum(int(r["folio_store_bytes"]) for r in fs_rows
                          if r["suite"] == key and r["phase"] == "populate" and r["case"] == "off"
                          and r["repeat"] == "1" and int(r["max_page_kb"]) == 2048)
                part = sum(int(r["folio_store_bytes"]) for r in fs_rows
                           if r["suite"] == key and r["phase"] == "populate" and r["case"] == "off"
                           and r["repeat"] == "1" and int(r["max_page_kb"]) == 2048 and int(r["size_kib"]) in bset)
            pcts.append(100.0 * part / tot if tot else 0.0)
        ax2.bar(x2, pcts, bottom=bottom2, width=0.55, label=bname)
        bottom2 += np.array(pcts)
    ax2.set_xticks(x2)
    ax2.set_xticklabels([lbl for _, lbl in apps_r], fontsize=8.5)
    ax2.set_ylabel("初始分配字节占比 (%)")
    ax2.set_title("最大允许 2 MiB 时多负载首次分配页面大小对比", fontsize=9.5)
    ax2.set_ylim(0, 105)

    handles, leg_labels = ax1.get_legend_handles_labels()
    fig.legend(handles, leg_labels, loc="upper center", ncol=7, fontsize=8.2, bbox_to_anchor=(0.5, 1.0))
    fig.tight_layout(rect=[0, 0, 1, 0.91])
    fig.savefig(out_path)
    plt.close(fig)


def make_fig_swapin_order_dist(out_path: Path):
    rows = (
        list(csv.DictReader(open(DOCS / "mthp-full-breakdown-20261206/brk-rocks-order.csv")))
        + list(csv.DictReader(open(DOCS / "mthp-full-breakdown-20261206/brk-apps-order.csv")))
    )
    apps = [
        ("rocks", "RocksDB"),
        ("silo", "Silo"),
        ("faiss", "FAISS"),
        ("gapbs-sssp", "GAPBS-SSSP"),
        ("gapbs-bc", "GAPBS-BC"),
        ("seq", "顺序扫描"),
    ]
    bins = [
        ("4K", {4}),
        ("16K", {16}),
        ("32K", {32}),
        ("64K", {64}),
        ("128K-512K", {128, 256, 512}),
        ("1M-2M", {1024, 2048}),
    ]
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.6, 4.2), dpi=250, sharey=True)
    x = np.arange(len(apps))
    for ax, pol, title in [
        (ax1, "static", "静态 2 MiB：换入缺页页面大小占比（按换入次数）"),
        (ax2, "full", "本文系统（上限 2 MiB）：换入缺页页面大小占比（按换入次数）"),
    ]:
        bottom = np.zeros(len(apps))
        for bname, bset in bins:
            pcts = []
            for app, _ in apps:
                sub = [r for r in rows if r["app"] == app and r["policy"] == pol and int(r["max_kb"]) == 2048]
                tot = sum(int(r["faults"]) for r in sub)
                part = sum(int(r["faults"]) for r in sub if int(r["size_kb"]) in bset)
                pcts.append(100.0 * part / tot if tot else 0.0)
            ax.bar(x, pcts, bottom=bottom, width=0.58, label=bname)
            bottom += np.array(pcts)
        ax.set_xticks(x)
        ax.set_xticklabels([lbl for _, lbl in apps], fontsize=8.5)
        ax.set_title(title, fontsize=9.5)
        ax.set_ylim(0, 105)
    ax1.set_ylabel("换入次数占比 (%)")
    handles, leg_labels = ax1.get_legend_handles_labels()
    fig.legend(handles, leg_labels, loc="upper center", ncol=6, fontsize=8.5, bbox_to_anchor=(0.5, 1.0))
    fig.tight_layout(rect=[0, 0, 1, 0.91])
    fig.savefig(out_path)
    plt.close(fig)


def make_fig_rdma_traffic(out_path: Path):
    rows = list(csv.DictReader(open(DOCS / "mthp-full-breakdown-20261206/sweep-9orders.csv")))
    sizes = [4, 16, 32, 64, 128, 256, 512, 1024, 2048]
    labels = ["4K", "16K", "32K", "64K", "128K", "256K", "512K", "1M", "2M"]
    specs = [
        ("rocks", "RocksDB"),
        ("silo", "Silo"),
        ("faiss", "FAISS"),
        ("gapbs-sssp", "GAPBS-SSSP"),
        ("gapbs-bc", "GAPBS-BC"),
        ("seq", "顺序扫描"),
    ]
    pols = [("static", "静态 mTHP", "o"), ("plan2", "仅换入控制", "s"), ("full", "本文系统", "^")]
    fig, axes = plt.subplots(2, 3, figsize=(11.6, 4.45), dpi=250)
    x = np.arange(len(sizes))
    for ax, (app, title) in zip(axes.flat, specs):
        for pol, name, mk in pols:
            vals = {}
            for s in sizes:
                arr = [
                    (float(r["read_mib"]) + float(r["write_mib"])) / 1024.0
                    for r in rows if r["app"] == app and r["policy"] == pol and int(r["max_kb"]) == s
                ]
                if arr:
                    vals[s] = statistics.median(arr)
            ax.plot(x, [vals[s] for s in sizes], marker=mk, markersize=4.5, linewidth=1.5, label=name)
        ax.set_title(f"{title} RDMA 总流量 (GiB)", fontsize=9.5)
        ax.set_xticks(x)
        ax.set_xticklabels(labels, fontsize=7.5)
        ax.tick_params(axis="y", labelsize=8)
    handles, leg_labels = axes[0, 0].get_legend_handles_labels()
    fig.legend(handles, leg_labels, loc="upper center", ncol=3, fontsize=9, bbox_to_anchor=(0.5, 1.0))
    fig.tight_layout(rect=[0, 0, 1, 0.93])
    fig.savefig(out_path)
    plt.close(fig)


def make_fig_adc_breakdown(out_path: Path):
    rows = (
        list(csv.DictReader(open(DOCS / "mthp-full-breakdown-20261206/brk-rocks-adc.csv")))
        + list(csv.DictReader(open(DOCS / "mthp-full-breakdown-20261206/brk-apps-adc.csv")))
    )
    apps = [
        ("rocks", "RocksDB"),
        ("silo", "Silo"),
        ("faiss", "FAISS"),
        ("gapbs-sssp", "GAPBS-SSSP"),
        ("seq", "顺序扫描"),
    ]

    def get_s(app, pol, stage):
        for r in rows:
            if r["app"] == app and r["policy"] == pol and int(r["max_kb"]) == 2048 and r["stage"] == stage:
                return float(r["total_ns"]) / 1e9
        return 0.0

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.6, 4.35), dpi=250)
    x = np.arange(len(apps))
    w = 0.34

    # Left: Swap-in (do_swap_page) breakdown
    swapin_parts = [
        ("backend_read_sync", "RDMA 同步读 (backend_read_sync)"),
        ("cgroup_account", "cgroup 记账/直接回收"),
        ("alloc_only", "物理页分配 (非 cgroup)"),
        ("other_swapin", "其余换入内核路径"),
    ]
    for pi, (pol, offset, hatch) in enumerate([("static", -w / 2, None), ("full", w / 2, "//")]):
        bottom = np.zeros(len(apps))
        for idx, (key, lbl) in enumerate(swapin_parts):
            vals = []
            for app, _ in apps:
                tot = get_s(app, pol, "do_swap_page")
                rd = get_s(app, pol, "backend_read_sync")
                cg = get_s(app, pol, "cgroup_account")
                al = max(0.0, get_s(app, pol, "alloc_page") - cg)
                ot = max(0.0, tot - rd - cg - al)
                m = {"backend_read_sync": rd, "cgroup_account": cg, "alloc_only": al, "other_swapin": ot}
                vals.append(m[key])
            ax1.bar(
                x + offset, vals, width=w, bottom=bottom,
                color=f"C{idx}", hatch=hatch, edgecolor="white" if hatch else None,
                label=lbl if pi == 0 else None,
            )
            bottom += np.array(vals)
    ax1.set_xticks(x)
    ax1.set_xticklabels([lbl for _, lbl in apps], fontsize=8.5)
    ax1.set_ylabel("累计线程耗时 (秒)")
    ax1.set_title("换入路径 do_swap_page 分解（左柱: 静态 2M，右斜线柱: 本文）", fontsize=9.2)
    ax1.set_ylim(0, 82)
    ax1.legend(fontsize=7.6, loc="upper center", ncol=2)

    # Right: Reclaim / swap-out (reclaim_folio_list) breakdown
    reclaim_parts = [
        ("backend_write", "RDMA 写回 (backend_write)"),
        ("check_references", "页访问位检查 (check_references)"),
        ("try_to_unmap", "解除映射 (try_to_unmap)"),
        ("slot_tlb", "槽位分配 + TLB 刷新"),
        ("other_reclaim", "其余回收路径"),
    ]
    for pi, (pol, offset, hatch) in enumerate([("static", -w / 2, None), ("full", w / 2, "//")]):
        bottom = np.zeros(len(apps))
        for idx, (key, lbl) in enumerate(reclaim_parts):
            vals = []
            for app, _ in apps:
                tot = get_s(app, pol, "reclaim_folio_list")
                wr = get_s(app, pol, "backend_write")
                cr = get_s(app, pol, "check_references")
                un = get_s(app, pol, "try_to_unmap")
                st = get_s(app, pol, "alloc_swap_slot") + get_s(app, pol, "tlb_flush_dirty")
                ot = max(0.0, tot - wr - cr - un - st)
                m = {"backend_write": wr, "check_references": cr, "try_to_unmap": un, "slot_tlb": st, "other_reclaim": ot}
                vals.append(m[key])
            ax2.bar(
                x + offset, vals, width=w, bottom=bottom,
                color=f"C{idx}", hatch=hatch, edgecolor="white" if hatch else None,
                label=lbl if pi == 0 else None,
            )
            bottom += np.array(vals)
    ax2.set_xticks(x)
    ax2.set_xticklabels([lbl for _, lbl in apps], fontsize=8.5)
    ax2.set_ylabel("累计线程耗时 (秒)")
    ax2.set_title("回收路径 reclaim_folio_list 分解（左柱: 静态 2M，右斜线柱: 本文）", fontsize=9.2)
    ax2.set_ylim(0, 96)
    ax2.legend(fontsize=7.5, loc="upper center", ncol=2)

    fig.tight_layout()
    fig.savefig(out_path)
    plt.close(fig)


# ---------- Clean block-diagram helpers (matplotlib default palette, no decoration) ----------

def _box(ax, x, y, w, h, text, fc="white", ec="#222222", lw=1.0, fontsize=8.5, bold=False):
    patch = FancyBboxPatch(
        (x, y), w, h,
        boxstyle="round,pad=0.012,rounding_size=0.02",
        facecolor=fc, edgecolor=ec, linewidth=lw,
    )
    ax.add_patch(patch)
    ax.text(
        x + w / 2, y + h / 2, text,
        ha="center", va="center",
        fontsize=fontsize, fontweight="bold" if bold else "normal",
        color="#111111", linespacing=1.28,
    )


def _arrow(ax, x1, y1, x2, y2, label=None, lx=None, ly=None, fontsize=7.5, color="#333333", rad=0.0):
    arr = FancyArrowPatch(
        (x1, y1), (x2, y2),
        arrowstyle="-|>", mutation_scale=10,
        linewidth=1.0, color=color,
        connectionstyle=f"arc3,rad={rad}",
    )
    ax.add_patch(arr)
    if label:
        tx = (x1 + x2) / 2 if lx is None else lx
        ty = (y1 + y2) / 2 if ly is None else ly
        ax.text(tx, ty, label, ha="center", va="center", fontsize=fontsize, color="#222222",
                bbox=dict(boxstyle="square,pad=0.1", fc="white", ec="none"))


def make_fig_arch_lifecycle(out_path: Path):
    fig, ax = plt.subplots(figsize=(11.6, 3.1), dpi=250)
    ax.set_xlim(0, 10)
    ax.set_ylim(0, 3.4)
    ax.axis("off")

    # Column titles
    ax.text(1.45, 3.22, "内核观测入口", ha="center", va="center", fontsize=9.5, fontweight="bold", color="#111111")
    ax.text(5.0, 3.22, "共享热度表与控制状态", ha="center", va="center", fontsize=9.5, fontweight="bold", color="#111111")
    ax.text(8.55, 3.22, "三时刻控制与远端交换", ha="center", va="center", fontsize=9.5, fontweight="bold", color="#111111")

    # Left column: Observation hooks
    _box(ax, 0.2, 2.25, 2.5, 0.72, "缺页换入路径\ndo_swap_page()", fc="#F4F8FC", ec="#1F77B4", fontsize=8.3)
    _box(ax, 0.2, 1.32, 2.5, 0.72, "MGLRU 页表老化扫描\nvmscan.c (PTE Accessed)", fc="#F4F8FC", ec="#1F77B4", fontsize=8.3)
    _box(ax, 0.2, 0.38, 2.5, 0.72, "硬件采样回调\nIntel PEBS (NMI)", fc="#F4F8FC", ec="#1F77B4", fontsize=8.3)

    # Middle column: Shared data structures
    _box(ax, 3.45, 2.18, 3.1, 0.80,
         "512 项无锁线程流表 + memcg 窗口\n前向连续区间计数 / 利用率 ρ / 阶上限",
         fc="#FFFFFF", ec="#333333", fontsize=8.0)
    _box(ax, 3.45, 0.92, 3.1, 1.05,
         "有界虚拟地址热度表 heat_region[2^17]\n64 KiB/项 (392 B), 覆盖 8 GiB 活跃空间\nactivity[16] / samples[16] / sample_epoch",
         fc="#FFFFFF", ec="#333333", fontsize=8.0)
    _box(ax, 3.45, 0.25, 3.1, 0.48,
         "并发与失效：256 分片 raw_spinlock | mapping_epoch",
         fc="#F5F5F5", ec="#666666", fontsize=7.6)

    # Right column: 3 lifecycle actions + RDMA
    _box(ax, 7.3, 2.30, 2.5, 0.66, "1. 换入粒度决策\n选择读入阶 (4K – 2M)", fc="#FFF6EC", ec="#FF7F0E", fontsize=8.1)
    _box(ax, 7.3, 1.46, 2.5, 0.66, "2. 驻留原地拆分\nkhugepaged 异步 + 同步回收", fc="#FFF6EC", ec="#FF7F0E", fontsize=8.1)
    _box(ax, 7.3, 0.62, 2.5, 0.66, "3. 驻留按需合并\n跨窗口确认 (可独立关闭)", fc="#FFF6EC", ec="#FF7F0E", fontsize=8.1)
    _box(ax, 7.3, 0.05, 2.5, 0.40, "RDMA 远端内存后端 (4K – 2M)", fc="#F2F8F2", ec="#2CA02C", fontsize=7.9, bold=True)

    # Arrows: Left -> Middle
    _arrow(ax, 2.7, 2.61, 3.45, 2.58)
    _arrow(ax, 2.7, 1.68, 3.45, 1.62)
    _arrow(ax, 2.7, 0.74, 3.45, 1.18, label="trylock", lx=3.06, ly=0.80, fontsize=7.0)

    # Arrows: Middle -> Right
    _arrow(ax, 6.55, 2.60, 7.3, 2.63)
    _arrow(ax, 6.55, 1.62, 7.3, 1.79)
    _arrow(ax, 6.55, 1.25, 7.3, 0.95)
    _arrow(ax, 8.55, 0.62, 8.55, 0.45)

    fig.tight_layout(pad=0.15)
    fig.savefig(out_path)
    plt.close(fig)


def make_fig_swapin_stream(out_path: Path):
    fig, ax = plt.subplots(figsize=(5.8, 5.2), dpi=250)
    ax.set_xlim(0, 6.0)
    ax.set_ylim(0, 6.4)
    ax.axis("off")

    _box(ax, 1.35, 5.72, 3.3, 0.52, "缺页换入入口\ndo_swap_page(pid, mm, addr)", fc="#F4F8FC", ec="#1F77B4", fontsize=8.3, bold=True)

    # Left branch: Thread stream predictor
    _box(ax, 0.15, 4.32, 2.65, 0.95,
         "线程级流表 (512 项无锁)\n按 pid + mm 追踪 64 KiB 区间\n前向跨 >=3 区间且步长 <=2M?",
         fc="#FFFFFF", ec="#1F77B4", fontsize=7.8)
    _box(ax, 0.15, 2.88, 2.65, 0.85,
         "命中顺序流预测\n对下一个未换入 2 MiB\n远端 extent 放开 order-9",
         fc="#F2F8F2", ec="#2CA02C", fontsize=7.8)

    # Right branch: memcg window & headroom
    _box(ax, 3.20, 4.32, 2.65, 0.95,
         "memcg 利用率窗口控制\n首次 50 ms 快速确认流式 (>=85%)\n常规 250 ms 窗口按 ρ 调阶上限",
         fc="#FFFFFF", ec="#333333", fontsize=7.8)
    _box(ax, 3.20, 2.88, 2.65, 0.85,
         "cgroup 内存余量裁剪\n按剩余配额限制换入阶\ncharge 失败暂停放宽 250 ms",
         fc="#FFF6EC", ec="#FF7F0E", fontsize=7.8)

    # Merge & Execute
    _box(ax, 0.85, 1.55, 4.3, 0.78,
         "合成最终换入阶 order，发起 RDMA 读入\n按 1/16 概率打标大页，MGLRU 清除前收集实际访问比例 ρ",
         fc="#F4F8FC", ec="#1F77B4", fontsize=8.0)
    _box(ax, 0.85, 0.30, 4.3, 0.72,
         "窗口反馈更新\nρ < 35% (压力下 < 50%) 降阶 | 连续 ρ >= 75% 升阶",
         fc="#F5F5F5", ec="#555555", fontsize=7.9)

    _arrow(ax, 2.45, 5.72, 1.48, 5.27)
    _arrow(ax, 3.55, 5.72, 4.52, 5.27)
    _arrow(ax, 1.48, 4.32, 1.48, 3.73, label="是", lx=1.25, ly=4.03)
    _arrow(ax, 4.52, 4.32, 4.52, 3.73)
    _arrow(ax, 1.48, 2.88, 2.25, 2.33)
    _arrow(ax, 4.52, 2.88, 3.75, 2.33)
    _arrow(ax, 3.00, 1.55, 3.00, 1.02)
    _arrow(ax, 5.15, 0.66, 5.85, 4.78, label="回写 ρ", lx=5.52, ly=2.05, fontsize=7.2, rad=0.22)

    fig.tight_layout(pad=0.15)
    fig.savefig(out_path)
    plt.close(fig)


def make_fig_pebs_collision(out_path: Path):
    fig, ax = plt.subplots(figsize=(5.8, 5.2), dpi=250)
    ax.set_xlim(0, 6.0)
    ax.set_ylim(0, 6.4)
    ax.axis("off")

    _box(ax, 0.55, 5.58, 4.9, 0.64,
         "1. Intel PEBS NMI 回调 -> raw_spin_trylock_irqsave\n定位 64 KiB 桶 (遇锁竞争直接丢弃，绝不阻塞)",
         fc="#F4F8FC", ec="#1F77B4", fontsize=8.0)

    _box(ax, 0.55, 4.42, 4.9, 0.78,
         "2. 固定 2 s 采样周期清零\nnow - sample_epoch > 2 s -> 整区清零 samples[16]\n更新窗口起点，饱和递增 samples[i] (预取失效同步清零)",
         fc="#FFFFFF", ec="#333333", fontsize=7.8)

    _box(ax, 0.55, 3.22, 4.9, 0.78,
         "3. read_split_heat() 锁外逐桶聚合\n释放 rmap 与页表锁后复制 32 个 64 KiB 桶快照\n仅统计当前 2 s 周期内纯 PEBS 样本数 m 与命中页数 D",
         fc="#FFFFFF", ec="#333333", fontsize=7.8)

    _box(ax, 0.35, 1.75, 5.3, 1.02,
         "4. 双边界碰撞检验（纯整数无除法，H_max = 256）\n条件 A：m >= 4 且 m >= 2D（小样本强碰撞，误判 <= 2.67e-5）\n条件 B：D * (H_max + m) <= H_max * m（防 50%+ 热点误拆）",
         fc="#FFF6EC", ec="#FF7F0E", fontsize=7.8, bold=False)

    _box(ax, 0.25, 0.32, 2.55, 0.85,
         "两条件均满足\n判定为真稀疏 PMD\n允许逐页拆出冷子页",
         fc="#F2F8F2", ec="#2CA02C", fontsize=8.0)
    _box(ax, 3.20, 0.32, 2.55, 0.85,
         "任一条件不满足\n判定为密集 / 样本不足\n保留 2 MiB PMD 不拆",
         fc="#F5F5F5", ec="#666666", fontsize=8.0)

    _arrow(ax, 3.0, 5.58, 3.0, 5.20)
    _arrow(ax, 3.0, 4.42, 3.0, 4.00)
    _arrow(ax, 3.0, 3.22, 3.0, 2.77)
    _arrow(ax, 2.1, 1.75, 1.52, 1.17, label="通过", lx=1.50, ly=1.48)
    _arrow(ax, 3.9, 1.75, 4.48, 1.17, label="拦截", lx=4.50, ly=1.48)

    fig.tight_layout(pad=0.15)
    fig.savefig(out_path)
    plt.close(fig)


def make_fig_mglru_split(out_path: Path):
    fig, ax = plt.subplots(figsize=(5.8, 5.2), dpi=250)
    ax.set_xlim(0, 6.0)
    ax.set_ylim(0, 6.4)
    ax.axis("off")

    _box(ax, 0.45, 5.42, 5.1, 0.78,
         "1. MGLRU 页表老化扫描 (vmscan.c，持 PTE 锁)\n统计全部页在区间内的 order >= 4 大页 young 子页数\n稀疏且非流式 -> trylock 入队 512 项有界去重队列",
         fc="#F4F8FC", ec="#1F77B4", fontsize=7.8)

    _box(ax, 0.45, 4.22, 5.1, 0.78,
         "2. 释放 PTE 锁唤醒 khugepaged，异步安全取页\nmmap_read_trylock + folio_walk 核对 mapping_epoch 取引用\n立即释放 mmap_lock -> folio_trylock (rmap 防 anon_vma 悬空)",
         fc="#FFFFFF", ec="#333333", fontsize=7.7)

    _box(ax, 0.45, 2.86, 5.1, 0.92,
         "3. 目标阶选择循环（修复单热页拒拆）\nPTE 老化大页允许降至最小允许阶 floor_ord\norder == floor_ord 且冷页占比 >= 50% -> 直接放行\n执行 split_folio_to_order(folio, target_order)",
         fc="#FFF6EC", ec="#FF7F0E", fontsize=7.8)

    _box(ax, 0.25, 1.48, 2.55, 0.85,
         "含热子页的子 folio\n置 active 移入热链表\n继续驻留本地 DRAM",
         fc="#F2F8F2", ec="#2CA02C", fontsize=7.9)
    _box(ax, 3.20, 1.48, 2.55, 0.85,
         "纯冷子 folio\n留待回收与换出\n释放本地 DRAM 配额",
         fc="#F5F5F5", ec="#666666", fontsize=7.9)

    _box(ax, 0.45, 0.28, 5.1, 0.70,
         "4. 冷却防抖与独立开关\n写入 1 s 拆合冷却时间戳；支持关闭后台 16/64 KiB 合并",
         fc="#FFFFFF", ec="#555555", fontsize=7.9)

    _arrow(ax, 3.0, 5.42, 3.0, 5.00)
    _arrow(ax, 3.0, 4.22, 3.0, 3.78)
    _arrow(ax, 2.1, 2.86, 1.52, 2.33)
    _arrow(ax, 3.9, 2.86, 4.48, 2.33)
    _arrow(ax, 1.52, 1.48, 2.35, 0.98)
    _arrow(ax, 4.48, 1.48, 3.65, 0.98)

    fig.tight_layout(pad=0.15)
    fig.savefig(out_path)
    plt.close(fig)


# ---------- Plain, undecorated PPTX helpers ----------

def add_text(slide, left, top, width, height, text, size=14, bold=False, color=C_TEXT,
             align=PP_ALIGN.LEFT, line_spacing=1.22):
    tb = slide.shapes.add_textbox(left, top, width, height)
    tf = tb.text_frame
    tf.word_wrap = True
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = Pt(2)
    p = tf.paragraphs[0]
    p.alignment = align
    p.line_spacing = line_spacing
    r = p.add_run()
    r.text = text
    r.font.name = FONT_PPT
    r.font.size = Pt(size)
    r.font.bold = bold
    r.font.color.rgb = color
    return tb


def add_header(slide, title, page_num, total_pages=19):
    add_text(slide, Inches(0.65), Inches(0.42), Inches(11.8), Inches(0.55),
             title, size=22, bold=True, color=C_BLACK)
    add_text(slide, Inches(11.6), Inches(7.05), Inches(1.05), Inches(0.28),
             f"{page_num} / {total_pages}", size=10, color=C_GRAY, align=PP_ALIGN.RIGHT)


def add_bullets(slide, left, top, width, height, items, size=13, space_after=8):
    """Plain bullet list: each item is either (lead, body) or a plain string."""
    tb = slide.shapes.add_textbox(left, top, width, height)
    tf = tb.text_frame
    tf.word_wrap = True
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = Pt(2)
    for idx, item in enumerate(items):
        p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
        p.space_after = Pt(space_after)
        p.line_spacing = 1.24
        if isinstance(item, tuple):
            lead, body = item
            r0 = p.add_run()
            r0.text = "• " + lead + "："
            r0.font.name = FONT_PPT
            r0.font.size = Pt(size)
            r0.font.bold = True
            r0.font.color.rgb = C_BLACK
            r1 = p.add_run()
            r1.text = body
            r1.font.name = FONT_PPT
            r1.font.size = Pt(size)
            r1.font.color.rgb = C_TEXT
        else:
            r0 = p.add_run()
            r0.text = "• " + item
            r0.font.name = FONT_PPT
            r0.font.size = Pt(size)
            r0.font.color.rgb = C_TEXT
    return tb


def add_plain_table(slide, left, top, width, height, headers, rows_data, col_widths=None):
    tbl_shape = slide.shapes.add_table(len(rows_data) + 1, len(headers), left, top, width, height)
    tbl = tbl_shape.table
    if col_widths:
        for i, w in enumerate(col_widths):
            tbl.columns[i].width = w
    for j, h in enumerate(headers):
        cell = tbl.cell(0, j)
        cell.fill.solid()
        cell.fill.fore_color.rgb = C_TBL_HDR
        cell.vertical_anchor = MSO_ANCHOR.MIDDLE
        p = cell.text_frame.paragraphs[0]
        p.alignment = PP_ALIGN.LEFT if j == 0 else PP_ALIGN.RIGHT
        r = p.add_run()
        r.text = h
        r.font.name = FONT_PPT
        r.font.size = Pt(11)
        r.font.bold = True
        r.font.color.rgb = C_BLACK
    for i, row in enumerate(rows_data):
        for j, val in enumerate(row):
            cell = tbl.cell(i + 1, j)
            cell.fill.solid()
            cell.fill.fore_color.rgb = C_WHITE
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            p = cell.text_frame.paragraphs[0]
            p.alignment = PP_ALIGN.LEFT if j == 0 else PP_ALIGN.RIGHT
            r = p.add_run()
            r.text = val
            r.font.name = FONT_PPT
            r.font.size = Pt(10.5)
            r.font.color.rgb = C_TEXT
    return tbl_shape


def build_deck():
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    setup_mpl_default()

    f1 = IMG_DIR / "fig1_dilemma.png"
    f2 = IMG_DIR / "fig2_rdma_ab.png"
    f3 = IMG_DIR / "fig3_mechanisms.png"
    f4 = IMG_DIR / "fig4_phase_shift.png"
    f5 = IMG_DIR / "fig5_ratios.png"
    f6 = IMG_DIR / "fig6_ablation.png"
    fa = IMG_DIR / "fig_arch_lifecycle.png"
    fb = IMG_DIR / "fig_swapin_stream.png"
    fc = IMG_DIR / "fig_pebs_collision.png"
    fd = IMG_DIR / "fig_mglru_split.png"
    fs1 = IMG_DIR / "fig_sweep_throughput.png"
    fs2 = IMG_DIR / "fig_alloc_pagesize.png"
    fs3 = IMG_DIR / "fig_swapin_order_dist.png"
    fs4 = IMG_DIR / "fig_rdma_traffic.png"
    fs5 = IMG_DIR / "fig_adc_breakdown.png"
    make_fig1_dilemma(f1)
    make_fig2_rdma_ab(f2)
    make_fig3_mechanisms(f3)
    make_fig4_phase_shift(f4)
    make_fig5_ratios(f5)
    make_fig6_ablation(f6)
    make_fig_arch_lifecycle(fa)
    make_fig_swapin_stream(fb)
    make_fig_pebs_collision(fc)
    make_fig_mglru_split(fd)
    make_fig_sweep_throughput(fs1)
    make_fig_alloc_pagesize(fs2)
    make_fig_swapin_order_dist(fs3)
    make_fig_rdma_traffic(fs4)
    make_fig_adc_breakdown(fs5)

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank = prs.slide_layouts[6]

    # Slide 1: Cover (plain text only)
    s = prs.slides.add_slide(blank)
    add_text(s, Inches(0.8), Inches(2.2), Inches(11.7), Inches(1.4),
             "面向远端内存交换的全生命周期多粒度透明大页控制",
             size=34, bold=True, color=C_BLACK, line_spacing=1.25)
    add_text(s, Inches(0.8), Inches(3.8), Inches(11.0), Inches(0.7),
             "基于 Linux v6.18.38 多尺寸透明大页（4 KiB – 2 MiB）与 InfiniBand RDMA 的设计与实测",
             size=17, color=C_GRAY)
    add_text(s, Inches(0.8), Inches(5.3), Inches(11.0), Inches(0.6),
             "测试平台：双路 Xeon Silver 4216 + 48 GiB InfiniBand RDMA 远端内存池  |  2026-12-07",
             size=12, color=C_GRAY)

    # Slide 2: Background & Motivation
    s = prs.slides.add_slide(blank)
    add_header(s, "1. 研究背景：静态多粒度大页在远端内存下的两难", 2)
    add_bullets(s, Inches(0.65), Inches(1.3), Inches(5.35), Inches(5.4), [
        ("Linux 6.18 mTHP 机制", "支持 4 KiB 至 2 MiB 共 9 档匿名大页（order 0、2–9），可合并缺页中断与 RDMA 读写请求。"),
        ("大页在顺序流下收益巨大", "50% 本地内存下，顺序扫描从静态 4 KiB 升至 2 MiB 吞吐提升 10.0 倍（171k → 1,705k ops/s）；Silo 静态 16 KiB 比 4 KiB 高 54.3%。"),
        ("静态大页引发偏斜负载悬崖", "静态 2 MiB 下 RocksDB 流量放大 10.7 倍、吞吐下降 59.5%（P99 升至 785 µs）；FAISS 流量放大 32.0 倍（P99 升至 3,626 µs）。"),
        ("静态单档与进程级开关不足", "单一固定页尺寸无法兼顾顺序扫描与随机点查；进程级 prctl 只能全进程开/关 THP，无法处理单进程内阶段切换或并发混合负载。"),
    ], size=12.8, space_after=12)
    s.shapes.add_picture(str(f1), Inches(6.2), Inches(1.4), width=Inches(6.5))

    # Slide 3: Core Insight
    s = prs.slides.add_slide(blank)
    add_header(s, "2. 核心洞察：仅控制缺页换入粒度存在三处盲区", 3)
    add_bullets(s, Inches(0.65), Inches(1.25), Inches(11.9), Inches(5.6), [
        ("盲区一：已驻留大页在命中本地时不触发换入缺页", "应用启动期首次匿名缺页或上一顺序扫描阶段留下的 2 MiB 大页，若后续转为只访问其中 1–2 个 4 KiB 子页，因始终命中本地 DRAM 不会进入 swap-in 路径；仅控制换入粒度或阶段边界改写 sysfs 均无法拆掉已驻留大页，导致 2,044 KiB 冷数据持续挤占配额并在换出时整页写放大。"),
        ("盲区二：2 MiB PMD 页表仅有单个硬件 Accessed 位", "不拆破 PMD 映射时无法从页表区分内部 512 个子页的冷热，必须借助硬件采样（Intel PEBS）定位子页热度。"),
        ("盲区三：小样本直接估计稀疏度存在严重向下偏差", "对均匀密集访问的 512 页 PMD，m 个独立 PEBS 样本覆盖页数期望为 E[D] = 512·[1 − (511/512)^m]。当 m = 20 时仅覆盖 19.6 页（3.8% ≤ 50%），导致向量检索（FAISS）与顺序扫描的真密集 PMD 被误判为稀疏并拆碎。"),
        ("盲区四：启动期初始低上限会永久碎化远端大页槽位", "在启用 bypass_swapcache 时，若顺序扫描首轮受初始 16 KiB 上限约束把 2 MiB 远端 extent 拆碎读入，原 order-9 远端槽位被立即释放，后续 20 余秒永久退化为 ~219 KiB/WR（请求数膨胀 9.2 倍）。"),
    ], size=13, space_after=14)

    # Slide 4: RDMA Cost Model
    s = prs.slides.add_slide(blank)
    add_header(s, "3. RDMA 硬件传输代价模型标定", 4)
    add_bullets(s, Inches(0.65), Inches(1.3), Inches(5.4), Inches(5.3), [
        ("为什么不用应用回归拟合", "在真实应用上联合回归请求数 N 与总字节 B 存在 B ≈ 4 KiB·N 共线性，会产生负截距且样本外预测误差偏大。"),
        ("9 档纯顺序微基准直接标定", "在 4 KiB–2 MiB 共 9 档静态顺序扫描下直接测量平均单次 RDMA 请求传输大小 s 与单请求耗时 T_WR(s)。"),
        ("线性代价模型（R^2 = 0.9978）", "T_WR(s) = α + β·s，其中固定每请求开销 α = 4.233 µs/WR，单位字节传输开销 β = 0.07398 µs/KiB（等效双向有效带宽 12.89 GiB/s）。"),
        ("半带宽临界粒度 s* = 57.22 KiB", "当传输粒度小于 ~64 KiB 时性能受限于 RDMA 请求速率（α 主导）；大于 64 KiB 后进入带宽主导区（β 主导），决定了拆分目标阶与局部合并的合理边界。"),
    ], size=12.8, space_after=12)
    s.shapes.add_picture(str(f2), Inches(6.25), Inches(1.45), width=Inches(6.4))

    # Slide 5: System Architecture & Heat Table
    s = prs.slides.add_slide(blank)
    add_header(s, "4. 系统架构与热度跟踪数据结构（Linux 6.18.38）", 5)
    s.shapes.add_picture(str(fa), Inches(0.65), Inches(1.08), width=Inches(12.0))
    add_bullets(s, Inches(0.65), Inches(4.42), Inches(12.0), Inches(2.55), [
        ("有界虚拟地址热度表（struct heat_region）", "131,072 项（2^17 桶）定长数组，每项覆盖 64 KiB 虚拟地址区间（16 个 4 KiB 子页），单表覆盖 8 GiB 活跃空间；字段紧凑排布为 392 B/项（满足 <= 400 B 静态断言）。"),
        ("每子页记录内容", "activity[16]（MGLRU 老化时间戳）、sample_time[16]（PEBS 时间戳）、samples[16]（2 s 固定周期内 u8 饱和计数）、sample_epoch（2 s 统计周期起点），以及区域级拆合冷却时间戳。"),
        ("失效与并发安全", "进程 munmap/mremap 递增映射版本号 mm->hermit_mapping_epoch，O(1) 丢弃过期历史；256 把分片 raw_spinlock 保护桶访问，PEBS NMI 回调仅用 raw_spin_trylock_irqsave，遇锁竞争直接丢弃样本。"),
    ], size=11.6, space_after=7)

    # Slide 6: Implementation Detail 1 (Swap-in & Thread Stream)
    s = prs.slides.add_slide(blank)
    add_header(s, "5. 实现细节（一）：缺页换入控制与线程级顺序流预测", 6)
    add_bullets(s, Inches(0.65), Inches(1.22), Inches(6.05), Inches(5.7), [
        ("页内利用率抽样与阶上限调节", "换入安装大页时按 1/16 概率打标，在 MGLRU 清除页表 Accessed 位前收集实际访问子页比例 ρ；每 250 ms 窗口内若 ρ < 35%（有内存压力时 < 50%）降阶上限，连续 ρ >= 75% 逐级升阶。"),
        ("cgroup 余量裁剪与失败退避", "按 memcg 剩余配额限制换入最大阶；顺序流模式下允许放宽裁剪，一旦 mem_cgroup_swapin_charge_folio() 失败立即写入 250 ms 暂停期，防止直接回收抖动。"),
        ("线程级跨 64 KiB 区间前向流预测", "在 memcontrol.c 维护 512 项无锁哈希表（16 KiB BSS，不改 task_struct ABI），按 pid 与 mm 追踪每线程缺页所在的 64 KiB 区域号与上一次地址。"),
        ("精准区分长扫描与短块读", "仅当同一线程单调前向跨越 >= 3 个 64 KiB 区间且相邻步长 <= 2 MiB 时判定为顺序流（RocksDB 32 KiB 块误触发率 ~10^-7）；命中后对下一个 2 MiB 远端 extent 直接放开 order-9 换入。"),
        ("50 ms 快速流式确认", "memcg 首次窗口延迟设为 50 ms（样本 < 4 按 50 ms 续期），前向缺页率 >= 85% 时首个窗口即置位流式保护，消除前 500 ms 误拆空窗，并发混合负载（~50%）不误触发。"),
    ], size=11.4, space_after=8)
    s.shapes.add_picture(str(fb), Inches(6.85), Inches(1.25), width=Inches(5.85))

    # Slide 7: Implementation Detail 2 (PMD PEBS Collision)
    s = prs.slides.add_slide(blank)
    add_header(s, "6. 实现细节（二）：2 MiB PMD 稀疏识别与 PEBS 碰撞检验", 7)
    add_bullets(s, Inches(0.65), Inches(1.25), Inches(6.05), Inches(5.6), [
        ("固定 2 s 采样周期清零", "旧实现仅在距上次采样满 2 s 才清零单页计数，持续命中会跨多分钟累加饱和至 255；新实现在 heat_region 记录周期起点 sample_epoch，超期 2 s 后整区清零 samples[16] 并开启下一周期，预取失效同步清零对应页计数。"),
        ("纯 PEBS 统计口径分离", "read_split_heat() 在释放 rmap 与页表锁后逐桶复制快照，单独统计当前有效 2 s 周期内的纯 PEBS 样本总数 m（pebs_samples）与不重复命中子页数 D（pebs_hot），避免与页表 Accessed 位混算。"),
        ("双边界碰撞检验（纯整数无除法）", "令 H_max = n * split_max_hot_pct / 100（512 页 PMD 默认 256）：1）m >= 4 且 m >= 2D（均匀密集访问下误判概率 <= 2.67×10^-5）；2）D * (H_max + m) <= H_max * m（防 50%+ 热点 PMD 被误拆）。"),
        ("无全局耦合的逐页决策", "彻底移除此前导致 RocksDB 2 MiB 被全量误拦（25,442 次）的 memcg 级阶上限拦截逻辑，使单进程内同时存在密集扫描 PMD 与稀疏点查 PMD 时仍能逐页独立判定。"),
    ], size=11.6, space_after=10)
    s.shapes.add_picture(str(fc), Inches(6.85), Inches(1.25), width=Inches(5.85))

    # Slide 8: Implementation Detail 3 (MGLRU Async Split & Floor Order)
    s = prs.slides.add_slide(blank)
    add_header(s, "7. 实现细节（三）：MGLRU 异步老化拆分、目标阶选择与冷却", 8)
    add_bullets(s, Inches(0.65), Inches(1.25), Inches(6.05), Inches(5.6), [
        ("MGLRU 老化路径无阻塞观测", "在 vmscan.c 页表老化扫描中，对全部页均在扫描区间内的 order >= 4 PTE 映射匿名大页统计 young 子页数；若稀疏且非流式，以 spin_trylock_irqsave 入队至 512 项有界去重队列，释放页表锁后再唤醒 khugepaged。"),
        ("后台安全拆分协议", "khugepaged 消费队列时按页数扣减扫描预算；先持 mmap_read_trylock 通过 folio_walk 核对 mapping_epoch 与 folio 阶并取引用，立即释放 mmap_lock 后再 folio_trylock 执行 split_folio_to_order()，rmap_walk 配置 folio_lock_anon_vma_read 防悬空释放。"),
        ("修复最小目标阶单热页拒拆问题", "旧逻辑在目标阶循环中对所有阶统一要求 hits*2 >= len 且无 PEBS 时跳过 order-0，导致单热页 512 KiB 大页（99.2% 冷页）被拒拆；新逻辑允许 PTE 老化大页降至最小允许阶 floor_ord，在 order == floor_ord 且冷页 >= 50% 时直接放行。"),
        ("同步回收分离与冷却机制", "同步回收拆分后，含热子页的子 folio 置 active 移入热链表保护，纯冷子 folio 立即留待回收；拆合操作写入 1 s 冷却时间戳，并支持独立关闭后台 16/64 KiB 合并与原生 PMD 合并保护。"),
    ], size=11.4, space_after=9)
    s.shapes.add_picture(str(fd), Inches(6.85), Inches(1.25), width=Inches(5.85))

    # Slide 9: Sweep Throughput across 9 max page sizes
    s = prs.slides.add_slide(blank)
    add_header(s, "8. 全 9 档最大页面大小吞吐变化（6 负载 × 4 KiB – 2 MiB，50% 本地内存）", 9)
    s.shapes.add_picture(str(fs1), Inches(0.65), Inches(1.05), width=Inches(12.0))
    add_bullets(s, Inches(0.65), Inches(5.68), Inches(12.0), Inches(1.35), [
        ("消除大页性能悬崖", "在 2 MiB 上限下，本文系统相比静态 mTHP 将 RocksDB 吞吐提升 +102.0%（68.0k → 137.3k）、Silo +69.4%（236.6k → 400.9k）、FAISS +37.1%（596 → 818 QPS）、GAPBS-SSSP 加速 +40.9%（29.6 → 21.0 s）。"),
        ("对比仅换入控制", "在 RocksDB 256 KiB–2 MiB 上，本文系统借驻留拆分进一步领先仅换入控制 +12.3% 至 +49.2%；顺序扫描 64 KiB–1 MiB 反超仅换入控制 +6.7% 至 +30.3%。"),
    ], size=11.2, space_after=5)

    # Slide 10: Allocated page size distribution
    s = prs.slides.add_slide(blank)
    add_header(s, "9. 负载分配的页面大小分布（VMA / 分配器边界与多应用对比）", 10)
    s.shapes.add_picture(str(fs2), Inches(0.65), Inches(1.08), width=Inches(12.0))
    add_bullets(s, Inches(0.65), Inches(5.48), Inches(12.0), Inches(1.55), [
        ("分配粒度受用户态分配器与 VMA 对齐约束", "Memcached 采用 1 MiB slab 切分，即使系统开放 1 MiB / 2 MiB，初始加载后仍只分配 512 KiB（49.4%）、256 KiB（24.7%）、128 KiB（12.6%）与小页，不会产生 2 MiB 大页。"),
        ("连续大块匿名映射直接落入 2 MiB", "GAPBS-BFS、GAPBS-PR、Redis、YCSB 在开放 2 MiB 时首次填充阶段 99.9% 字节直接分配为 2 MiB 大页；若后续访问稀疏，驻留拆分成为释放冷内存的关键手段。"),
    ], size=11.4, space_after=6)

    # Slide 11: Swap-in page size distribution
    s = prs.slides.add_slide(blank)
    add_header(s, "10. 换入时的页面大小分布（最大 2 MiB：静态 mTHP vs 本文系统）", 11)
    s.shapes.add_picture(str(fs3), Inches(0.65), Inches(1.08), width=Inches(12.0))
    add_bullets(s, Inches(0.65), Inches(5.48), Inches(12.0), Inches(1.55), [
        ("静态 2 MiB 引发大页换入与队头阻塞", "RocksDB 静态 2 MiB 中 50.8% 换入落在 32–256 KiB，order-0 均耗时被拖慢至 23.1 µs；FAISS 静态 2 MiB 有 39.8% 换入落在 1–2 MiB，order-0 均耗时飙升至 118.9 µs。"),
        ("本文系统按访问密度集中至匹配粒度", "RocksDB / Silo / GAPBS 的 93.5%–99.3% 换入落入 4 KiB（RocksDB order-0 降至 9.2 µs，降 2.5 倍）；FAISS 集中在 16–64 KiB（95.2%），彻底消除 2 MiB 传输队头阻塞。"),
    ], size=11.4, space_after=6)

    # Slide 12: RDMA traffic across 9 max page sizes
    s = prs.slides.add_slide(blank)
    add_header(s, "11. 全 9 档 RDMA 读写总流量对比（6 负载 × 4 KiB – 2 MiB）", 12)
    s.shapes.add_picture(str(fs4), Inches(0.65), Inches(1.05), width=Inches(12.0))
    add_bullets(s, Inches(0.65), Inches(5.68), Inches(12.0), Inches(1.35), [
        ("静态 mTHP 随页尺寸增大出现严重流量放大", "从 4 KiB 增至 2 MiB，静态 mTHP 总流量在 RocksDB 放大 10.9 倍（17.7 → 193.4 GiB）、FAISS 放大 32.6 倍（2.7 → 88.0 GiB）、Silo 放大 5.2 倍（26.4 → 136.3 GiB）、GAPBS-SSSP 放大 4.9 倍。"),
        ("本文系统将非顺序负载流量压在低位平台", "在 2 MiB 上限下，本文系统较静态 mTHP 减少 RDMA 流量 57.4%–94.5%（RocksDB 26.4 GiB -86.3%、FAISS 4.9 GiB -94.5%、Silo 39.7 GiB -70.9%、GAPBS-SSSP 26.5 GiB -67.3%）。"),
    ], size=11.2, space_after=5)

    # Slide 13: 26-stage ADC latency breakdown
    s = prs.slides.add_slide(blank)
    add_header(s, "12. 26 阶段 ADC 延迟分解（2 MiB：换入与回收路径累计耗时）", 13)
    s.shapes.add_picture(str(fs5), Inches(0.65), Inches(1.05), width=Inches(12.0))
    add_bullets(s, Inches(0.65), Inches(5.58), Inches(12.0), Inches(1.45), [
        ("RDMA 读写与页表扫描双重下降", "RocksDB 2 MiB 下，本文较静态将 backend_read_sync 从 37.69 s 降至 14.66 s（-61.1%）、backend_write 从 32.62 s 降至 11.79 s（-63.9%），check_references 降 69.5%、try_to_unmap 降 73.0%。"),
        ("多负载收益与剩余瓶颈", "FAISS 换入总耗时从 20.53 s 降至 1.95 s（-90.5%）；GAPBS-SSSP 触发 206 次 PMD 拆分使 do_swap_page 从 56.55 s 降至 26.13 s；Silo 中 cgroup 直接回收仍占换入耗时 27.3%。"),
    ], size=11.3, space_after=5)

    # Slide 14: Mechanism Verification (n=8)
    s = prs.slides.add_slide(blank)
    add_header(s, "13. 单机制验证：8 轮随机配对实测与 95% 置信区间", 14)
    s.shapes.add_picture(str(f3), Inches(0.55), Inches(1.35), width=Inches(8.2))
    add_bullets(s, Inches(8.85), Inches(1.4), Inches(3.9), Inches(5.3), [
        ("顺序扫描 2 MiB", "线程级流预测使换入控制从 1,372k 升至 1,638.8k ops/s（静态 2 MiB 的 97.6%，P99 从 10.2 降至 0.3 µs）；加 50 ms 快速窗口后全系统达 1,607k。"),
        ("RocksDB 512 KiB / 2 MiB", "修复单热页拒拆后，512 KiB 异步拆分成功数从 98 增至 386（3.9 倍），8 轮配对提升 +12.49% ± 6.68%；2 MiB 提升 +6.99% ± 2.21%（RDMA 流量降 11.4%）。"),
        ("FAISS 2 MiB 碰撞消融", "开启 PEBS 碰撞检验后，误拆 PMD 从 214 降至 8（降幅 26.8 倍，阻断 806 次误拆），P99 从 1,556 恢复至 1,417 µs。"),
        ("基线与正确性核对", "零拆合基线 RocksDB 4 KiB 为 +2.70% ± 3.07%（95% CI 含 0）；磁盘 swap 扇区增量 0，内核日志 0 BUG/WARN。"),
    ], size=11.3, space_after=10)

    # Slide 15: Single-Process Phase Shift Experiment (n=8)
    s = prs.slides.add_slide(blank)
    add_header(s, "14. 单进程阶段切换实验：全库扫描 → 单键点查（n = 8 随机配对）", 15)
    s.shapes.add_picture(str(f4), Inches(1.35), Inches(1.15), width=Inches(10.6))
    add_bullets(s, Inches(0.65), Inches(5.38), Inches(12.0), Inches(1.6), [
        ("击败全部 9 档静态配置（8/8 轮全胜）", "本文系统两阶段总耗时中位数 9.71 s（RDMA 总流量 53.5 GiB 为全表最低），相对最佳静态档 16 KiB（10.78 s）加速 1.118 倍（Bonferroni 同时 95% 置信下界 1.041x > 1.0，流量省 49.1%），相对静态 4 KiB 加速 1.189 倍，相对静态 2 MiB 加速 1.885 倍（流量省 79.8%）。"),
        ("击败知晓相变时刻切换 sysfs 的强对手（8/8 轮全胜）", "外部在阶段边界立即改写 sysfs 从 2 MiB 切至 4 KiB，耗时仍为 10.89 s（本文快 1.122 倍，同时 95% 下界 1.078x，点查段快 1.38 倍，RDMA 流量省 54.8%），直接证明仅靠缺页/sysfs 控制无法拆掉已驻留的 2 MiB 大页。"),
    ], size=11.8, space_after=6)

    # Slide 16: Multi Local-Memory Ratios
    s = prs.slides.add_slide(blank)
    add_header(s, "15. 泛化验证：多本地内存比例（35% / 50% / 70%）", 16)
    s.shapes.add_picture(str(f5), Inches(0.6), Inches(1.35), width=Inches(6.6))
    add_bullets(s, Inches(7.45), Inches(1.45), Inches(5.25), Inches(5.2), [
        ("35% 本地内存（高换页压力，n = 2）", "本文系统耗时 12.49 / 12.70 s（RDMA 70 GiB），比静态 4 KiB（14.64 s）快 +16.2%，比静态 16 KiB（15.33 s）快 +21.7% 且点查 P99 低 6.4 倍（64 vs 412 µs），比静态 2 MiB（21.45 s）快 +70.4%（流量省 4.2 倍）。"),
        ("50% 本地内存（基准配额，n = 8）", "本文系统 9.71 s 全面领先全部 9 档静态与边界切 sysfs，同时 95% 置信下界均严格大于 1.0。"),
        ("70% 本地内存（宽松配额，n = 2）", "本文系统 6.26 / 6.68 s，仍比边界切 sysfs（8.06 s）快 +24.5%（流量省 50%）、比静态 2 MiB（13.28 s）快 +105%，与静态 4K/16K 持平。"),
        ("规律总结", "本地内存越紧张，驻留大页内冷数据挤占容量的代价越高，本文驻留拆分的相对收益越大。"),
    ], size=12.2, space_after=12)

    # Slide 17: Spatial Concurrent Mix
    s = prs.slides.add_slide(blank)
    add_header(s, "16. 单进程空间并发混合实验：4 扫描线程 + 4 点查线程（n = 3）", 17)
    add_plain_table(
        s, Inches(0.65), Inches(1.35), Inches(12.0), Inches(3.25),
        ["配置", "总耗时 (s)", "扫描线程 (s)", "点查线程 (s)", "点查 P99 (µs)", "RDMA 总流量 (GiB)"],
        [
            ["静态 4 KiB（进程级 prctl 关 THP）", "8.71", "8.71", "4.59", "47.8", "23.19"],
            ["静态 2 MiB（进程级 prctl 开 THP）", "9.79", "8.53", "9.65", "315.1", "122.29"],
            ["本文系统（上限 512 KiB）", "7.47", "7.46", "4.03", "56.8", "29.21"],
            ["本文系统（上限 2 MiB）", "7.92", "7.92", "4.60", "58.3", "28.01"],
            ["静态 16 KiB", "5.80", "5.69", "5.65", "68.6", "43.48"],
            ["静态 64 KiB", "7.41", "6.09", "7.27", "129.6", "85.12"],
        ],
        col_widths=[Inches(3.6), Inches(1.5), Inches(1.6), Inches(1.6), Inches(1.7), Inches(2.0)],
    )
    add_bullets(s, Inches(0.65), Inches(4.88), Inches(12.0), Inches(1.9), [
        ("同时击败进程级 prctl 两端", "同一 RocksDB 实例（6.3 GiB 缓存、3.15 GiB 本地限额）中，前 1/4 键空间做 Zipf 点查、后 3/4 键空间并发扫描；本文系统（7.47–7.92 s）同时快于关 THP（8.71 s）与开 THP（9.79 s），较静态 2 MiB 降低 5.4 倍点查 P99 与 4.3 倍 RDMA 流量。"),
        ("与静态 16 KiB 的权衡", "静态 16 KiB 在总耗时上占优（5.80 s），但点查 P99 高 +20.8%（68.6 vs 56.8 µs）且 RDMA 流量多 +55.2%（43.5 vs 28.0 GiB）。"),
    ], size=12.5, space_after=8)

    # Slide 18: Orthogonal Ablation & Overhead
    s = prs.slides.add_slide(blank)
    add_header(s, "17. 正交机制消融与后台 CPU / dTLB 开销账本", 18)
    s.shapes.add_picture(str(f6), Inches(0.55), Inches(1.35), width=Inches(6.35))
    add_plain_table(
        s, Inches(7.1), Inches(1.4), Inches(5.6), Inches(2.15),
        ["配置 (RocksDB 2 MiB)", "PMD 拆分", "khugepaged CPU", "dTLB Walk"],
        [
            ["仅换入控制", "0", "0.39 s", "133.26M (0.28%)"],
            ["仅拆分模式 (关合并)", "956", "0.56 s (<0.9%)", "132.66M (-0.5%)"],
            ["全功能 (含 16/64K 合并)", "492", "0.42 s", "138.37M (+3.8%)"],
        ],
        col_widths=[Inches(1.85), Inches(0.95), Inches(1.35), Inches(1.45)],
    )
    add_bullets(s, Inches(7.1), Inches(3.85), Inches(5.6), Inches(2.9), [
        ("正交消融结论", "偏斜负载收益 100% 来自换入控制与驻留拆分；关闭后台 16/64 KiB 合并后，512 KiB 与 2 MiB 吞吐分别升至 146.5k（+15.2%）与 137.2k（+12.4%），均高于开启合并模式，且 P99 再降 ~10 µs。"),
        ("后台 CPU 开销极低", "拆分 956 张 PMD 时 khugepaged 仅消耗 0.56 s CPU（占 8 核总预算 <0.9%），kswapd0 为 0 s。"),
        ("无 dTLB 恶化", "拆分稀疏 2 MiB PMD 未增加 dTLB walk（132.66M vs 133.26M，反降 0.5%）。"),
    ], size=11.8, space_after=9)

    # Slide 19: Limitations & Conclusion
    s = prs.slides.add_slide(blank)
    add_header(s, "18. 局限性、边界条件与总结", 19)
    add_bullets(s, Inches(0.65), Inches(1.25), Inches(12.0), Inches(5.6), [
        ("局限一：L3 缓存常驻热点的 PEBS 盲区", "L3 miss 事件（0x1d3）不采样完全命中 22 MiB L3 的热键，对应 PMD 因零样本被保守保留以防误换出；实测对比 L2 miss 事件（0x10d1）在顺序流下 NMI 开销偏高，仍需按需低频采样方案。"),
        ("局限二：三阶段相变第三段扫描的远端槽位碎化", "点查阶段拆分并换出后，远端槽位碎化为 4–64 KiB，导致第三段再次全扫描（5.69 s）慢于未拆分的静态 16 KiB（3.59 s）；后续需结合远端 extent 重整恢复大块连续槽位。"),
        ("局限三：架构与介质边界", "本文实测结论限定于页式 RDMA 远端内存交换；非 Intel 平台 16 KiB–1 MiB PTE 映射仍可凭硬件 Accessed 位工作，2 MiB PMD 信号可移植至 AMD IBS / ARM SPE。"),
        ("核心工作总结", "1）用 9 档微基准标定 RDMA 传输代价模型（s* = 57.2 KiB，R^2 = 0.9978）；2）在 Linux 6.18.38 实现换入线程流预测 + 驻留 PEBS 碰撞检验与 MGLRU 异步拆分；3）在单 RocksDB 实例阶段切换实验上 8/8 轮击败全部 9 档静态配置（+11.8% 至 +88.5%）及阶段边界切换 sysfs（+12.2%，流量省 54.8%），且后台 CPU < 0.9%、零 dTLB 恶化。"),
        ("下一步计划", "整理内核子模块与主仓库提交；基于现有实测数据与中文草稿完成英文投稿初稿。"),
    ], size=12.5, space_after=12)

    prs.save(str(OUT_PPTX))
    print(f"SAVED: {OUT_PPTX} ({OUT_PPTX.stat().st_size} bytes, {len(prs.slides)} slides)")


if __name__ == "__main__":
    build_deck()
