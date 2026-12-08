#!/usr/bin/env python3
"""Plot 9-order workload sweep, RDMA traffic, 26-stage ADC latency breakdown,
and per-order swap-in cost for Hermit-6 mTHP evaluation."""

import csv
import os
from collections import defaultdict
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

DATA_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "../../../../docs/pebs/mthp-full-breakdown-20261206")
)
OUT_DIR = DATA_DIR

SIZES = [4, 16, 32, 64, 128, 256, 512, 1024, 2048]
SIZE_LABELS = ["4K", "16K", "32K", "64K", "128K", "256K", "512K", "1M", "2M"]

COLORS = {
    "static": "#d62728",
    "plan2": "#1f77b4",
    "full": "#2ca02c",
    "full-age": "#9467bd",
}
MARKERS = {
    "static": "o",
    "plan2": "s",
    "full": "^",
    "full-age": "D",
}

plt.rcParams.update({
    "font.size": 10,
    "axes.titlesize": 11,
    "axes.labelsize": 10,
    "legend.fontsize": 8.5,
    "xtick.labelsize": 8.5,
    "ytick.labelsize": 8.5,
    "axes.grid": True,
    "grid.alpha": 0.3,
    "figure.dpi": 160,
})


def load_csv(name):
    with open(os.path.join(DATA_DIR, name), newline="") as f:
        return list(csv.DictReader(f))


def plot_fig1_throughput():
    sweep = load_csv("sweep-9orders.csv")
    age = load_csv("age-rocks.csv")
    by_key = {(r["app"], int(r["max_kb"]), r["policy"]): r for r in sweep + age}

    specs = [
        ("rocks", "RocksDB (Zipfian Read)", "Throughput (kops/s) ↑", lambda r: float(r["rate"]) / 1e3, True),
        ("silo", "Silo (OLTP TPC-C)", "Throughput (ktxn/s) ↑", lambda r: float(r["rate"]) / 1e3, False),
        ("faiss", "FAISS (IVF-Flat ANN)", "Throughput (QPS) ↑", lambda r: float(r["rate"]), False),
        ("gapbs-bc", "GAPBS-BC (Graph)", "Execution Time (s) ↓", lambda r: float(r["run_sec"]), False),
        ("gapbs-sssp", "GAPBS-SSSP (Graph)", "Execution Time (s) ↓", lambda r: float(r["run_sec"]), False),
        ("seq", "Seq-Scan (Streaming)", "Throughput (M pages/s) ↑", lambda r: float(r["rate"]) / 1e6, False),
    ]

    fig, axes = plt.subplots(2, 3, figsize=(14.5, 8.0), sharex=True)
    x = np.arange(len(SIZES))

    for ax, (app, title, ylabel, fn, has_age) in zip(axes.flat, specs):
        for pol, label in [("static", "static"), ("plan2", "plan2 (joint_ctl)"), ("full", "full (+split/merge+PMD)")]:
            ys = [fn(by_key[(app, sz, pol)]) for sz in SIZES]
            ax.plot(x, ys, color=COLORS[pol], marker=MARKERS[pol], linewidth=2.0, markersize=5.5, label=label)
        if has_age:
            age_szs = [64, 128, 256, 512, 1024, 2048]
            ax_x = [SIZES.index(s) for s in age_szs]
            ax_y = [fn(by_key[(app, s, "full-age")]) for s in age_szs]
            ax.plot(ax_x, ax_y, color=COLORS["full-age"], marker=MARKERS["full-age"],
                    linewidth=1.8, linestyle="--", markersize=5, label="full-age (+MGLRU aging)")

        # Annotate 2M full vs static
        st_2m = fn(by_key[(app, 2048, "static")])
        fl_2m = fn(by_key[(app, 2048, "full")])
        p2_2m = fn(by_key[(app, 2048, "plan2")])
        if "↓" in ylabel:
            gain_st = (st_2m / fl_2m - 1.0) * 100.0
            gain_p2 = (p2_2m / fl_2m - 1.0) * 100.0
        else:
            gain_st = (fl_2m / st_2m - 1.0) * 100.0
            gain_p2 = (fl_2m / p2_2m - 1.0) * 100.0
        ax.set_title(f"{title}\n2M full: {gain_st:+.1f}% vs static, {gain_p2:+.1f}% vs plan2", fontsize=10)
        ax.set_ylabel(ylabel)
        ax.set_xticks(x)
        ax.set_xticklabels(SIZE_LABELS, rotation=30)
        ax.legend(loc="best", frameon=True, framealpha=0.85)

    fig.suptitle("Hermit-6 mTHP Performance Across All 9 Max Page Sizes (4 KiB – 2 MiB, 50% Local DRAM)", fontsize=13, y=0.98)
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    out = os.path.join(OUT_DIR, "fig1_throughput_9orders.png")
    fig.savefig(out)
    plt.close(fig)
    print("Saved", out)


def plot_fig2_rdma_traffic():
    sweep = load_csv("sweep-9orders.csv")
    by_key = {(r["app"], int(r["max_kb"]), r["policy"]): r for r in sweep}

    specs = [
        ("rocks", "RocksDB"),
        ("silo", "Silo"),
        ("faiss", "FAISS"),
        ("gapbs-bc", "GAPBS-BC"),
        ("gapbs-sssp", "GAPBS-SSSP"),
        ("seq", "Seq-Scan"),
    ]

    fig, axes = plt.subplots(2, 3, figsize=(14.5, 7.6), sharex=True)
    x = np.arange(len(SIZES))

    for ax, (app, title) in zip(axes.flat, specs):
        for pol, label in [("static", "static"), ("plan2", "plan2"), ("full", "full")]:
            ys = [(float(by_key[(app, sz, pol)]["read_mib"]) + float(by_key[(app, sz, pol)]["write_mib"])) / 1024.0 for sz in SIZES]
            ax.plot(x, ys, color=COLORS[pol], marker=MARKERS[pol], linewidth=2.0, markersize=5.5, label=label)
        st_2m = (float(by_key[(app, 2048, "static")]["read_mib"]) + float(by_key[(app, 2048, "static")]["write_mib"])) / 1024.0
        fl_2m = (float(by_key[(app, 2048, "full")]["read_mib"]) + float(by_key[(app, 2048, "full")]["write_mib"])) / 1024.0
        red = (1.0 - fl_2m / st_2m) * 100.0
        ax.set_title(f"{title} (2M: {st_2m:.1f} → {fl_2m:.1f} GiB, {-red:+.1f}%)", fontsize=10)
        ax.set_ylabel("Total RDMA Traffic (GiB)")
        ax.set_xticks(x)
        ax.set_xticklabels(SIZE_LABELS, rotation=30)
        ax.legend(loc="best", frameon=True, framealpha=0.85)

    fig.suptitle("Total RDMA Read + Write Traffic Across All 9 Max Page Sizes (4 KiB – 2 MiB)", fontsize=13, y=0.98)
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    out = os.path.join(OUT_DIR, "fig2_rdma_traffic_9orders.png")
    fig.savefig(out)
    plt.close(fig)
    print("Saved", out)


def plot_fig3_adc_breakdown():
    rows = load_csv("brk-rocks-adc.csv") + load_csv("brk-apps-adc.csv")
    adc = defaultdict(dict)
    for r in rows:
        adc[(r["app"], int(r["max_kb"]), r["policy"])][r["stage"]] = int(r["total_ns"]) / 1e9

    def get(k, st):
        return adc[k].get(st, 0.0)

    # Panel A (left): 6 workloads at 2048K (static/plan2/full)
    # Panel B (right): RocksDB across 4K, 64K, 512K, 1024K, 2048K (static/plan2/full)
    fig, axes = plt.subplots(2, 2, figsize=(15.5, 9.2))

    app_groups = [
        ("rocks", 2048, "Rocks\n2M"),
        ("silo", 2048, "Silo\n2M"),
        ("faiss", 2048, "FAISS\n2M"),
        ("gapbs-bc", 2048, "BC\n2M"),
        ("gapbs-sssp", 2048, "SSSP\n2M"),
        ("seq", 2048, "Seq\n2M"),
    ]
    rocks_groups = [
        ("rocks", 4, "4K"),
        ("rocks", 64, "64K"),
        ("rocks", 512, "512K"),
        ("rocks", 1024, "1M"),
        ("rocks", 2048, "2M"),
    ]

    pols = ["static", "plan2", "full"]
    pol_short = ["S", "P", "F"]

    # Swap-in non-overlapping components of do_swap_page
    def swapin_parts(k):
        tot = get(k, "do_swap_page")
        rd = get(k, "backend_read_sync") + get(k, "backend_read_submit") + get(k, "backend_poll_load")
        cg = get(k, "cgroup_account")
        al_rem = max(0.0, get(k, "alloc_page") - cg)
        other = max(0.0, tot - rd - cg - al_rem)
        return [rd, cg, al_rem, other]

    swapin_labels = ["RDMA Read (backend_read_sync)", "Memcg Account / Direct Reclaim", "Page Alloc (non-cgroup)", "Lookup / Lock / PTE / Other"]
    swapin_colors = ["#d62728", "#ff7f0e", "#9467bd", "#7f7f7f"]

    # Reclaim non-overlapping components of reclaim_folio_list
    def reclaim_parts(k):
        tot = get(k, "reclaim_folio_list")
        wr = get(k, "backend_write")
        chk = get(k, "check_references")
        unm = get(k, "try_to_unmap")
        slot = get(k, "alloc_swap_slot")
        tlb = get(k, "tlb_flush_dirty")
        other = max(0.0, tot - wr - chk - unm - slot - tlb)
        return [wr, chk, unm, slot, tlb, other]

    reclaim_labels = ["RDMA Write (backend_write)", "check_references", "try_to_unmap", "alloc_swap_slot", "tlb_flush_dirty", "Swapcache / LRU / Other"]
    reclaim_colors = ["#1f77b4", "#ff7f0e", "#2ca02c", "#9467bd", "#17becf", "#bcbd22"]

    def draw_grouped_stack(ax, groups, part_fn, labels, colors, title, ylabel):
        bar_w = 0.24
        group_gap = 1.05
        xs = []
        xlabels = []
        group_centers = []
        data = [[] for _ in labels]
        for gi, (app, sz, glabel) in enumerate(groups):
            base_x = gi * group_gap
            group_centers.append(base_x + bar_w)
            for pi, pol in enumerate(pols):
                xi = base_x + pi * (bar_w + 0.03)
                xs.append(xi)
                xlabels.append(pol_short[pi])
                parts = part_fn((app, sz, pol))
                for ci, v in enumerate(parts):
                    data[ci].append(v)

        xs = np.array(xs)
        bottom = np.zeros(len(xs))
        for ci, (lbl, col) in enumerate(zip(labels, colors)):
            vals = np.array(data[ci])
            ax.bar(xs, vals, width=bar_w, bottom=bottom, color=col, label=lbl, edgecolor="white", linewidth=0.4)
            bottom += vals

        ax.set_xticks(xs)
        ax.set_xticklabels(xlabels, fontsize=7.5)
        ax.set_ylabel(ylabel)
        ax.set_title(title, fontsize=10.5)
        # Add group labels below
        y_min, y_max = ax.get_ylim()
        ax.set_ylim(0, y_max * 1.28)
        for gc, (_, _, glabel) in zip(group_centers, groups):
            ax.text(gc, -y_max * 0.15, glabel, ha="center", va="top", fontsize=9, fontweight="bold")
        ax.legend(loc="upper center", ncol=2, fontsize=7.8, frameon=True, framealpha=0.92)

    draw_grouped_stack(axes[0, 0], app_groups, swapin_parts, swapin_labels, swapin_colors,
                       "Swap-in Path (do_swap_page) — 6 Workloads @ 2 MiB (S=static, P=plan2, F=full)",
                       "Cumulative Thread Time (s)")
    draw_grouped_stack(axes[0, 1], rocks_groups, swapin_parts, swapin_labels, swapin_colors,
                       "Swap-in Path (do_swap_page) — RocksDB Across Max Page Sizes",
                       "Cumulative Thread Time (s)")
    draw_grouped_stack(axes[1, 0], app_groups, reclaim_parts, reclaim_labels, reclaim_colors,
                       "Swap-out / Reclaim Path (reclaim_folio_list) — 6 Workloads @ 2 MiB",
                       "Cumulative Thread Time (s)")
    draw_grouped_stack(axes[1, 1], rocks_groups, reclaim_parts, reclaim_labels, reclaim_colors,
                       "Swap-out / Reclaim Path (reclaim_folio_list) — RocksDB Across Max Page Sizes",
                       "Cumulative Thread Time (s)")

    fig.suptitle("26-Stage ADC Latency Breakdown: Swap-in vs Reclaim/Swap-out (50% Local DRAM)", fontsize=13, y=0.985)
    fig.tight_layout(rect=[0, 0.03, 1, 0.96])
    out = os.path.join(OUT_DIR, "fig3_adc_latency_breakdown.png")
    fig.savefig(out)
    plt.close(fig)
    print("Saved", out)


def plot_fig4_order_cost():
    rows = load_csv("brk-rocks-order.csv") + load_csv("brk-apps-order.csv")
    by_key = defaultdict(dict)
    for r in rows:
        by_key[(r["app"], int(r["max_kb"]), r["policy"])][int(r["order"])] = (
            int(r["faults"]),
            float(r["avg_us"]),
        )

    orders = [0, 2, 3, 4, 5, 6, 7, 8, 9]
    ord_labels = ["4K\n(o0)", "16K\n(o2)", "32K\n(o3)", "64K\n(o4)", "128K\n(o5)", "256K\n(o6)", "512K\n(o7)", "1M\n(o8)", "2M\n(o9)"]
    sizes_kb = np.array([4 * (1 << o) for o in orders], dtype=float)

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(15.0, 5.8))

    # Left: Per-order average swap-in latency (us) at 2048K
    series = [
        ("rocks", "static", "RocksDB 2M — static", "#d62728", "o", "-"),
        ("rocks", "full", "RocksDB 2M — full", "#2ca02c", "^", "-"),
        ("faiss", "static", "FAISS 2M — static", "#ff7f0e", "s", "--"),
        ("gapbs-sssp", "static", "GAPBS-SSSP 2M — static", "#9467bd", "D", "--"),
        ("seq", "full", "Seq-Scan 2M — full", "#1f77b4", "v", "-"),
    ]
    for app, pol, label, col, mk, ls in series:
        xs, ys = [], []
        m = by_key[(app, 2048, pol)]
        for i, o in enumerate(orders):
            if o in m and m[o][0] >= 50:
                xs.append(i)
                ys.append(m[o][1])
        ax1.plot(xs, ys, color=col, marker=mk, linestyle=ls, linewidth=2.0, markersize=6, label=label)

    # Calibrated RDMA cost model: alpha=1.213 + beta=0.1021 * s_kb (plus ~4.5us kernel base)
    ax1.plot(np.arange(len(orders)), 5.0 + 0.1021 * sizes_kb, color="black", linestyle=":", linewidth=1.8,
             label=r"Model ref: $5.0 + 0.1021 \cdot s$ ($\mu$s)")
    ax1.set_yscale("log")
    ax1.set_xticks(np.arange(len(orders)))
    ax1.set_xticklabels(ord_labels)
    ax1.set_ylabel("Average Swap-in Fault Latency (µs, log scale)")
    ax1.set_title("Per-Order Swap-in Latency @ 2 MiB (≥50 faults)")
    ax1.legend(loc="upper left", fontsize=8.5, frameon=True, framealpha=0.88)

    # Right: Fault distribution by order group (o0=4K, o2=16K, o3-o4=32-64K, o5-o6=128-256K, o7-o9=512K-2M)
    buckets = [
        ("4K (o0)", [0]),
        ("16K (o2)", [2]),
        ("32K–64K (o3–o4)", [3, 4]),
        ("128K–256K (o5–o6)", [5, 6]),
        ("512K–2M (o7–o9)", [7, 8, 9]),
    ]
    b_colors = ["#2ca02c", "#17becf", "#1f77b4", "#ff7f0e", "#d62728"]

    groups = [
        ("rocks", "RocksDB 2M"),
        ("faiss", "FAISS 2M"),
        ("gapbs-sssp", "SSSP 2M"),
        ("seq", "Seq 2M"),
    ]
    pols = ["static", "plan2", "full"]
    pol_short = ["S", "P", "F"]
    xs = []
    xlabels = []
    centers = []
    pct_data = [[] for _ in buckets]
    bar_w = 0.25
    gap = 1.05
    for gi, (app, glbl) in enumerate(groups):
        bx = gi * gap
        centers.append(bx + bar_w)
        for pi, pol in enumerate(pols):
            xs.append(bx + pi * (bar_w + 0.03))
            xlabels.append(pol_short[pi])
            m = by_key[(app, 2048, pol)]
            tot = sum(v[0] for v in m.values()) or 1
            for bi, (_, olist) in enumerate(buckets):
                cnt = sum(m.get(o, (0, 0.0))[0] for o in olist)
                pct_data[bi].append(100.0 * cnt / tot)

    xs = np.array(xs)
    bottom = np.zeros(len(xs))
    for bi, ((blbl, _), col) in enumerate(zip(buckets, b_colors)):
        vals = np.array(pct_data[bi])
        ax2.bar(xs, vals, width=bar_w, bottom=bottom, color=col, label=blbl, edgecolor="white", linewidth=0.4)
        bottom += vals

    ax2.set_xticks(xs)
    ax2.set_xticklabels(xlabels, fontsize=8.5)
    ax2.set_ylim(0, 126)
    ax2.set_ylabel("Share of Swap-in Faults (%)")
    ax2.set_title("Swap-in Order Distribution @ 2 MiB (S=static, P=plan2, F=full)")
    for gc, (_, glbl) in zip(centers, groups):
        ax2.text(gc, -12, glbl, ha="center", va="top", fontsize=9.5, fontweight="bold")
    ax2.legend(loc="upper center", ncol=3, fontsize=7.8, frameon=True, framealpha=0.92)

    fig.suptitle("Per-Order Swap-in Cost & Granularity Shift Under Dynamic Order Control", fontsize=13, y=0.98)
    fig.tight_layout(rect=[0, 0.05, 1, 0.94])
    out = os.path.join(OUT_DIR, "fig4_order_swapin_cost.png")
    fig.savefig(out)
    plt.close(fig)
    print("Saved", out)


if __name__ == "__main__":
    plot_fig1_throughput()
    plot_fig2_rdma_traffic()
    plot_fig3_adc_breakdown()
    plot_fig4_order_cost()
