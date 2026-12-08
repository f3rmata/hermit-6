#!/usr/bin/env python3
"""Plot complete 6.18.38-hermit-m123 evaluation: 7 workloads x 9 orders,
Chameleon/Memtis-style residency-only 2x2 ablation, 26-stage ADC breakdown,
and per-order swap-in cost."""

import csv
import os
from collections import defaultdict
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

DATA_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "../../../../docs/pebs/mthp-m123-full-20261207")
)
OUT_DIR = DATA_DIR

SIZES = [4, 16, 32, 64, 128, 256, 512, 1024, 2048]
SIZE_LABELS = ["4K", "16K", "32K", "64K", "128K", "256K", "512K", "1M", "2M"]

COLORS = {
    "static": "#d62728",
    "residency-only": "#ff7f0e",
    "plan2": "#1f77b4",
    "split-only": "#2ca02c",
    "full-all": "#9467bd",
}
MARKERS = {
    "static": "o",
    "residency-only": "X",
    "plan2": "s",
    "split-only": "^",
    "full-all": "D",
}
LABELS = {
    "static": "static (native mTHP)",
    "residency-only": "residency-only (Chameleon/Memtis-style)",
    "plan2": "plan2 (swap-in joint_ctl only)",
    "split-only": "split-only (ours: swap-in + split)",
    "full-all": "full-all (ours: swap-in + split + merge)",
}

plt.rcParams.update({
    "font.size": 9.5,
    "axes.titlesize": 10.5,
    "axes.labelsize": 9.5,
    "legend.fontsize": 8.0,
    "xtick.labelsize": 8.2,
    "ytick.labelsize": 8.2,
    "axes.grid": True,
    "grid.alpha": 0.28,
    "figure.dpi": 160,
})


def load_csv(name):
    with open(os.path.join(DATA_DIR, name), newline="") as f:
        return list(csv.DictReader(f))


def load_all_sweep():
    rows = (
        load_csv("sweep-9orders.csv")
        + load_csv("memcached-9orders.csv")
        + load_csv("ablation-residency-rocks.csv")
        + load_csv("ablation-residency-apps.csv")
    )
    return {(r["app"], int(r["max_kb"]), r["policy"]): r for r in rows}


def plot_fig1_throughput():
    by_k = load_all_sweep()
    specs = [
        ("rocks", "RocksDB (Zipf Read)", "Throughput (kops/s) ↑", lambda r: float(r["rate"]) / 1e3),
        ("memcached", "Memcached (Skewed 5/95)", "Throughput (kops/s) ↑", lambda r: float(r["rate"]) / 1e3),
        ("silo", "Silo (YCSB OLTP)", "Throughput (ktxn/s) ↑", lambda r: float(r["rate"]) / 1e3),
        ("faiss", "FAISS (IVF-Flat ANN)", "Throughput (QPS) ↑", lambda r: float(r["rate"])),
        ("gapbs-bc", "GAPBS-BC (Graph)", "Execution Time (s) ↓", lambda r: float(r["run_sec"])),
        ("gapbs-sssp", "GAPBS-SSSP (Graph)", "Execution Time (s) ↓", lambda r: float(r["run_sec"])),
        ("seq", "Seq-Scan (Streaming)", "Throughput (M pages/s) ↑", lambda r: float(r["rate"]) / 1e6),
    ]

    fig, axes = plt.subplots(2, 4, figsize=(17.5, 8.2))
    x = np.arange(len(SIZES))

    for ax, (app, title, ylabel, fn) in zip(axes.flat[:7], specs):
        for pol in ["static", "residency-only", "plan2", "split-only", "full-all"]:
            xs, ys = [], []
            for i, sz in enumerate(SIZES):
                r = by_k.get((app, sz, pol))
                if r is not None:
                    xs.append(i)
                    ys.append(fn(r))
            if xs:
                ls = "--" if pol in ("residency-only", "full-all") else "-"
                ax.plot(xs, ys, color=COLORS[pol], marker=MARKERS[pol], linestyle=ls,
                        linewidth=1.9, markersize=5.2, label=LABELS[pol])
        st_2m = fn(by_k[(app, 2048, "static")])
        ro_2m = fn(by_k[(app, 2048, "residency-only")])
        so_2m = fn(by_k[(app, 2048, "split-only")])
        if "↓" in ylabel:
            g_st = (st_2m / so_2m - 1.0) * 100.0
            g_ro = (ro_2m / so_2m - 1.0) * 100.0
        else:
            g_st = (so_2m / st_2m - 1.0) * 100.0
            g_ro = (so_2m / ro_2m - 1.0) * 100.0
        ax.set_title(f"{title}\n2M split-only: {g_st:+.1f}% vs static, {g_ro:+.1f}% vs res-only", fontsize=9.5)
        ax.set_ylabel(ylabel)
        ax.set_xticks(x)
        ax.set_xticklabels(SIZE_LABELS, rotation=35)

    # 8th panel: shared legend + summary box
    ax_leg = axes.flat[7]
    ax_leg.axis("off")
    handles, labels = axes.flat[0].get_legend_handles_labels()
    ax_leg.legend(handles, labels, loc="center", fontsize=9.5, frameon=True, title="Policies (6.18.38-hermit-m123)", title_fontsize=10)

    fig.suptitle("Hermit-6 Latest Design (M1–M4): 7 Workloads × All 9 Max Page Sizes (50% Local DRAM)", fontsize=13, y=0.98)
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    out = os.path.join(OUT_DIR, "fig1_7apps_9orders_throughput.png")
    fig.savefig(out)
    plt.close(fig)
    print("Saved", out)


def plot_fig2_rdma():
    by_k = load_all_sweep()
    specs = [
        ("rocks", "RocksDB"),
        ("memcached", "Memcached"),
        ("silo", "Silo"),
        ("faiss", "FAISS"),
        ("gapbs-bc", "GAPBS-BC"),
        ("gapbs-sssp", "GAPBS-SSSP"),
        ("seq", "Seq-Scan"),
    ]
    fig, axes = plt.subplots(2, 4, figsize=(17.5, 7.8))
    x = np.arange(len(SIZES))

    for ax, (app, title) in zip(axes.flat[:7], specs):
        for pol in ["static", "residency-only", "plan2", "split-only"]:
            xs, ys = [], []
            for i, sz in enumerate(SIZES):
                r = by_k.get((app, sz, pol))
                if r is not None:
                    xs.append(i)
                    ys.append((float(r["read_mib"]) + float(r["write_mib"])) / 1024.0)
            if xs:
                ls = "--" if pol == "residency-only" else "-"
                ax.plot(xs, ys, color=COLORS[pol], marker=MARKERS[pol], linestyle=ls,
                        linewidth=1.9, markersize=5.2, label=LABELS[pol])
        ro_2m = (float(by_k[(app, 2048, "residency-only")]["read_mib"]) + float(by_k[(app, 2048, "residency-only")]["write_mib"])) / 1024.0
        so_2m = (float(by_k[(app, 2048, "split-only")]["read_mib"]) + float(by_k[(app, 2048, "split-only")]["write_mib"])) / 1024.0
        ax.set_title(f"{title} (2M: res-only {ro_2m:.1f} → ours {so_2m:.1f} GiB)", fontsize=9.5)
        ax.set_ylabel("Total RDMA Traffic (GiB)")
        ax.set_xticks(x)
        ax.set_xticklabels(SIZE_LABELS, rotation=35)

    ax_leg = axes.flat[7]
    ax_leg.axis("off")
    handles, labels = axes.flat[0].get_legend_handles_labels()
    ax_leg.legend(handles, labels, loc="center", fontsize=9.5, frameon=True, title="Policies")

    fig.suptitle("Total RDMA Read + Write Traffic Across 7 Workloads × All 9 Max Page Sizes", fontsize=13, y=0.98)
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    out = os.path.join(OUT_DIR, "fig2_7apps_9orders_rdma.png")
    fig.savefig(out)
    plt.close(fig)
    print("Saved", out)


def plot_fig3_residency_ablation():
    by_k = load_all_sweep()
    apps = [
        ("rocks", "RocksDB"),
        ("memcached", "Memcached"),
        ("silo", "Silo"),
        ("faiss", "FAISS"),
        ("gapbs-bc", "GAPBS-BC"),
        ("gapbs-sssp", "GAPBS-SSSP"),
        ("seq", "Seq-Scan"),
    ]
    pols = ["static", "residency-only", "plan2", "split-only"]
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(15.5, 5.6))

    x = np.arange(len(apps))
    w = 0.19

    # Left: Normalized performance @ 2048K (normalized to split-only = 1.0, higher is better)
    for pi, pol in enumerate(pols):
        vals = []
        for app, _ in apps:
            r = by_k[(app, 2048, pol)]
            r_so = by_k[(app, 2048, "split-only")]
            if app.startswith("gapbs"):
                vals.append(float(r_so["run_sec"]) / float(r["run_sec"]))
            else:
                vals.append(float(r["rate"]) / float(r_so["rate"]))
        bars = ax1.bar(x + (pi - 1.5) * w, vals, width=w, color=COLORS[pol], label=LABELS[pol], edgecolor="white", linewidth=0.5)
        if pol == "residency-only":
            for b, v in zip(bars, vals):
                ax1.text(b.get_x() + b.get_width() / 2, v + 0.02, f"{v:.2f}×", ha="center", va="bottom", fontsize=7.5, color="#b35900", fontweight="bold")

    ax1.axhline(1.0, color="gray", linestyle=":", linewidth=1.2)
    ax1.set_xticks(x)
    ax1.set_xticklabels([lbl for _, lbl in apps], rotation=20)
    ax1.set_ylim(0, 1.25)
    ax1.set_ylabel("Normalized Performance (vs split-only = 1.0, higher ↑)")
    ax1.set_title("2×2 Orthogonal Ablation @ 2 MiB: Performance")
    ax1.legend(loc="upper center", ncol=2, fontsize=7.8, frameon=True, framealpha=0.92)

    # Right: RDMA Traffic Ratio @ 2048K (relative to split-only = 1.0, lower is better) for 6 non-seq + seq
    for pi, pol in enumerate(pols):
        vals = []
        for app, _ in apps:
            r = by_k[(app, 2048, pol)]
            r_so = by_k[(app, 2048, "split-only")]
            gb = float(r["read_mib"]) + float(r["write_mib"])
            gb_so = float(r_so["read_mib"]) + float(r_so["write_mib"])
            vals.append(gb / gb_so)
        bars = ax2.bar(x + (pi - 1.5) * w, vals, width=w, color=COLORS[pol], label=LABELS[pol], edgecolor="white", linewidth=0.5)
        if pol == "residency-only":
            for b, v in zip(bars, vals):
                ax2.text(b.get_x() + b.get_width() / 2, v + 0.2, f"{v:.1f}×", ha="center", va="bottom", fontsize=7.5, color="#b35900", fontweight="bold")

    ax2.axhline(1.0, color="gray", linestyle=":", linewidth=1.2)
    ax2.set_xticks(x)
    ax2.set_xticklabels([lbl for _, lbl in apps], rotation=20)
    ax2.set_ylim(0, 17.5)
    ax2.set_ylabel("RDMA Traffic Amplification (vs split-only = 1.0×)")
    ax2.set_title("2×2 Orthogonal Ablation @ 2 MiB: RDMA Traffic")
    ax2.legend(loc="upper right", ncol=1, fontsize=7.8, frameon=True, framealpha=0.92)

    fig.suptitle("Why Residency-Side Splitting Alone (Chameleon/Memtis Paradigm) Falls Short Under High-Swap-Rate RDMA Swap", fontsize=12.5, y=0.98)
    fig.tight_layout(rect=[0, 0, 1, 0.94])
    out = os.path.join(OUT_DIR, "fig3_residency_only_ablation.png")
    fig.savefig(out)
    plt.close(fig)
    print("Saved", out)


def plot_fig4_adc_breakdown():
    rows = (
        load_csv("brk-rocks-adc.csv")
        + load_csv("brk-apps-adc.csv")
        + load_csv("memcached-adc.csv")
        + load_csv("brk-residency-rocks-adc.csv")
        + load_csv("brk-residency-apps-adc.csv")
    )
    adc = defaultdict(dict)
    for r in rows:
        adc[(r["app"], int(r["max_kb"]), r["policy"])][r["stage"]] = int(r["total_ns"]) / 1e9

    def get(k, st):
        return adc[k].get(st, 0.0)

    def swapin_parts(k):
        tot = get(k, "do_swap_page")
        rd = get(k, "backend_read_sync") + get(k, "backend_read_submit") + get(k, "backend_poll_load")
        cg = get(k, "cgroup_account")
        al_rem = max(0.0, get(k, "alloc_page") - cg)
        other = max(0.0, tot - rd - cg - al_rem)
        return [rd, cg, al_rem, other]

    def reclaim_parts(k):
        tot = get(k, "reclaim_folio_list")
        wr = get(k, "backend_write")
        chk = get(k, "check_references")
        unm = get(k, "try_to_unmap")
        slot = get(k, "alloc_swap_slot")
        tlb = get(k, "tlb_flush_dirty")
        other = max(0.0, tot - wr - chk - unm - slot - tlb)
        return [wr, chk, unm, slot, tlb, other]

    swapin_labels = ["RDMA Read (backend_read_sync)", "Memcg Account / Direct Reclaim", "Page Alloc (non-cgroup)", "Lookup / Lock / PTE / Other"]
    swapin_colors = ["#d62728", "#ff7f0e", "#9467bd", "#7f7f7f"]
    reclaim_labels = ["RDMA Write (backend_write)", "check_references", "try_to_unmap", "alloc_swap_slot", "tlb_flush_dirty", "Swapcache / LRU / Other"]
    reclaim_colors = ["#1f77b4", "#ff7f0e", "#2ca02c", "#9467bd", "#17becf", "#bcbd22"]

    groups = [
        ("rocks", 2048, "Rocks\n2M"),
        ("memcached", 2048, "Memc\n2M"),
        ("silo", 2048, "Silo\n2M"),
        ("faiss", 2048, "FAISS\n2M"),
        ("gapbs-bc", 2048, "BC\n2M"),
        ("gapbs-sssp", 2048, "SSSP\n2M"),
        ("seq", 2048, "Seq\n2M"),
    ]
    pols = ["static", "residency-only", "plan2", "split-only"]
    pol_short = ["S", "R", "P", "O"]

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(15.5, 9.2))

    def draw(ax, part_fn, labels, colors, title):
        bar_w = 0.19
        gap = 1.08
        xs, xlabels, centers = [], [], []
        data = [[] for _ in labels]
        for gi, (app, sz, glbl) in enumerate(groups):
            bx = gi * gap
            centers.append(bx + 1.5 * (bar_w + 0.02))
            for pi, pol in enumerate(pols):
                xs.append(bx + pi * (bar_w + 0.02))
                xlabels.append(pol_short[pi])
                for ci, v in enumerate(part_fn((app, sz, pol))):
                    data[ci].append(v)
        xs = np.array(xs)
        bottom = np.zeros(len(xs))
        for ci, (lbl, col) in enumerate(zip(labels, colors)):
            vals = np.array(data[ci])
            ax.bar(xs, vals, width=bar_w, bottom=bottom, color=col, label=lbl, edgecolor="white", linewidth=0.4)
            bottom += vals
        ax.set_xticks(xs)
        ax.set_xticklabels(xlabels, fontsize=7.5)
        ax.set_ylabel("Cumulative Thread Time (s)")
        ax.set_title(title, fontsize=10.8)
        _, ymax = ax.get_ylim()
        ax.set_ylim(0, ymax * 1.24)
        for gc, (_, _, glbl) in zip(centers, groups):
            ax.text(gc, -ymax * 0.13, glbl, ha="center", va="top", fontsize=9, fontweight="bold")
        ax.legend(loc="upper center", ncol=3, fontsize=8.2, frameon=True, framealpha=0.92)

    draw(ax1, swapin_parts, swapin_labels, swapin_colors,
         "Swap-in Path (do_swap_page) @ 2 MiB — S=static, R=residency-only, P=plan2, O=split-only (ours)")
    draw(ax2, reclaim_parts, reclaim_labels, reclaim_colors,
         "Swap-out / Reclaim Path (reclaim_folio_list) @ 2 MiB — S=static, R=residency-only, P=plan2, O=split-only (ours)")

    fig.suptitle("26-Stage ADC Latency Breakdown Across All 7 Workloads (6.18.38-hermit-m123, 50% Local DRAM)", fontsize=13, y=0.985)
    fig.tight_layout(rect=[0, 0.03, 1, 0.96])
    out = os.path.join(OUT_DIR, "fig4_adc_breakdown_7apps.png")
    fig.savefig(out)
    plt.close(fig)
    print("Saved", out)


def plot_fig5_order_cost():
    rows = (
        load_csv("brk-rocks-order.csv")
        + load_csv("brk-apps-order.csv")
        + load_csv("memcached-order.csv")
        + load_csv("brk-residency-rocks-order.csv")
        + load_csv("brk-residency-apps-order.csv")
    )
    by_k = defaultdict(dict)
    for r in rows:
        by_k[(r["app"], int(r["max_kb"]), r["policy"])][int(r["order"])] = (int(r["faults"]), float(r["avg_us"]))

    orders = [0, 2, 3, 4, 5, 6, 7, 8, 9]
    ord_labels = ["4K\n(o0)", "16K\n(o2)", "32K\n(o3)", "64K\n(o4)", "128K\n(o5)", "256K\n(o6)", "512K\n(o7)", "1M\n(o8)", "2M\n(o9)"]
    sizes_kb = np.array([4 * (1 << o) for o in orders], dtype=float)

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(15.5, 5.8))

    series = [
        ("memcached", "static", "Memcached 2M — static", "#d62728", "o", "-"),
        ("memcached", "residency-only", "Memcached 2M — residency-only", "#ff7f0e", "X", "--"),
        ("memcached", "split-only", "Memcached 2M — split-only (ours)", "#2ca02c", "^", "-"),
        ("rocks", "residency-only", "RocksDB 2M — residency-only", "#9467bd", "D", "--"),
        ("seq", "split-only", "Seq-Scan 2M — split-only (ours)", "#1f77b4", "v", "-"),
    ]
    for app, pol, label, col, mk, ls in series:
        xs, ys = [], []
        m = by_k[(app, 2048, pol)]
        for i, o in enumerate(orders):
            if o in m and m[o][0] >= 50:
                xs.append(i)
                ys.append(m[o][1])
        ax1.plot(xs, ys, color=col, marker=mk, linestyle=ls, linewidth=2.0, markersize=6, label=label)

    ax1.plot(np.arange(len(orders)), 4.233 + 0.07398 * sizes_kb, color="black", linestyle=":", linewidth=1.8,
             label=r"HW model: $4.23 + 0.0740 \cdot s$ ($\mu$s)")
    ax1.set_yscale("log")
    ax1.set_xticks(np.arange(len(orders)))
    ax1.set_xticklabels(ord_labels)
    ax1.set_ylabel("Average Swap-in Fault Latency (µs, log scale)")
    ax1.set_title("Per-Order Swap-in Latency @ 2 MiB (≥50 faults)")
    ax1.legend(loc="upper left", fontsize=8.0, frameon=True, framealpha=0.9)

    buckets = [
        ("4K (o0)", [0]),
        ("16K (o2)", [2]),
        ("32K–64K (o3–o4)", [3, 4]),
        ("128K–256K (o5–o6)", [5, 6]),
        ("512K–2M (o7–o9)", [7, 8, 9]),
    ]
    b_colors = ["#2ca02c", "#17becf", "#1f77b4", "#ff7f0e", "#d62728"]
    groups = [
        ("rocks", "Rocks 2M"),
        ("memcached", "Memc 2M"),
        ("faiss", "FAISS 2M"),
        ("gapbs-sssp", "SSSP 2M"),
        ("seq", "Seq 2M"),
    ]
    pols = ["static", "residency-only", "split-only"]
    pol_short = ["S", "R", "O"]
    xs, xlabels, centers = [], [], []
    pct_data = [[] for _ in buckets]
    bar_w = 0.25
    gap = 1.05
    for gi, (app, glbl) in enumerate(groups):
        bx = gi * gap
        centers.append(bx + bar_w)
        for pi, pol in enumerate(pols):
            xs.append(bx + pi * (bar_w + 0.03))
            xlabels.append(pol_short[pi])
            m = by_k[(app, 2048, pol)]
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
    ax2.set_xticklabels(xlabels, fontsize=8.2)
    ax2.set_ylim(0, 126)
    ax2.set_ylabel("Share of Swap-in Faults (%)")
    ax2.set_title("Swap-in Order Distribution @ 2 MiB (S=static, R=res-only, O=ours)")
    for gc, (_, glbl) in zip(centers, groups):
        ax2.text(gc, -12, glbl, ha="center", va="top", fontsize=9, fontweight="bold")
    ax2.legend(loc="upper center", ncol=3, fontsize=7.8, frameon=True, framealpha=0.92)

    fig.suptitle("Per-Order Swap-in Cost & Granularity Shift: Static vs Residency-Only vs Ours", fontsize=13, y=0.98)
    fig.tight_layout(rect=[0, 0.05, 1, 0.94])
    out = os.path.join(OUT_DIR, "fig5_order_swapin_cost.png")
    fig.savefig(out)
    plt.close(fig)
    print("Saved", out)


if __name__ == "__main__":
    plot_fig1_throughput()
    plot_fig2_rdma()
    plot_fig3_residency_ablation()
    plot_fig4_adc_breakdown()
    plot_fig5_order_cost()
