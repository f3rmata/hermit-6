#!/usr/bin/env python3
"""Plot 6-workload x 9-max-page-size x 3-policy sweep results."""
import argparse
import csv
from collections import defaultdict
from pathlib import Path
import statistics

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np

MAX_PAGES = [4, 16, 32, 64, 128, 256, 512, 1024, 2048]
LABELS = ['4K', '16K', '32K', '64K', '128K', '256K', '512K', '1M', '2M']
APPS = [
    ('rocks', 'RocksDB (Zipf Seek)', 'Throughput (k ops/s)', 1e-3),
    ('faiss', 'FAISS (IVF Search)', 'Throughput (QPS)', 1.0),
    ('silo', 'Silo (YCSB OLTP)', 'Throughput (k tps)', 1e-3),
    ('gapbs-bc', 'GAPBS-BC (Graph)', 'Speed (1 / sec)', 1.0),
    ('gapbs-sssp', 'GAPBS-SSSP (Graph)', 'Speed (1 / sec)', 1.0),
    ('seq', 'Sequential Scan', 'Throughput (k ops/s)', 1e-3),
]
STYLES = {
    'static': dict(label='Static mTHP (No Control)', color='#d62728', marker='o', ls='--', lw=2.0),
    'plan2':  dict(label='Plan 2 (Swap-in Control)', color='#1f77b4', marker='s', ls='-.', lw=2.0),
    'full':   dict(label='Full Hermit (Plan 2 + Split + Recheck)', color='#2ca02c', marker='^', ls='-', lw=2.4),
}


def load_data(csv_path):
    grouped = defaultdict(list)
    with open(csv_path, newline='') as f:
        for row in csv.DictReader(f):
            key = (row['app'], int(row['max_kb']), row['policy'])
            grouped[key].append(row)
    agg = {}
    for key, rows in grouped.items():
        agg[key] = {
            k: statistics.median(float(r[k]) for r in rows)
            for k in ('rate', 'run_sec', 'p99_us', 'read_mib', 'write_mib',
                      'read_wrs', 'write_wrs', 'splits', 'merges', 'local_pct')
        }
    return agg


def plot_throughput(agg, outdir):
    fig, axes = plt.subplots(2, 3, figsize=(16, 9), sharex=True)
    x = np.arange(len(MAX_PAGES))
    for ax, (app, title, ylabel, scale) in zip(axes.flat, APPS):
        for pol, st in STYLES.items():
            ys = [agg[(app, kb, pol)]['rate'] * scale if (app, kb, pol) in agg else np.nan
                  for kb in MAX_PAGES]
            ax.plot(x, ys, **st)
        ax.set_title(title, fontsize=12, fontweight='bold')
        ax.set_ylabel(ylabel, fontsize=10)
        ax.set_xticks(x)
        ax.set_xticklabels(LABELS, rotation=30)
        ax.grid(True, alpha=0.3)
    handles, labels = axes[0, 0].get_legend_handles_labels()
    fig.legend(handles, labels, loc='upper center', ncol=3, frameon=True, fontsize=11, bbox_to_anchor=(0.5, 0.99))
    fig.suptitle('Throughput vs. Max mTHP Page Size (50% Local DRAM / 50% Remote RDMA)', fontsize=14, fontweight='bold', y=1.03)
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    fig.savefig(outdir / 'fig1_throughput_vs_maxpage.png', dpi=180, bbox_inches='tight')
    plt.close(fig)


def plot_traffic(agg, outdir):
    fig, axes = plt.subplots(2, 3, figsize=(16, 9), sharex=True)
    x = np.arange(len(MAX_PAGES))
    for ax, (app, title, _, _) in zip(axes.flat, APPS):
        for pol, st in STYLES.items():
            ys = [(agg[(app, kb, pol)]['read_mib'] + agg[(app, kb, pol)]['write_mib']) / 1024.0
                  if (app, kb, pol) in agg else np.nan
                  for kb in MAX_PAGES]
            ax.plot(x, ys, **st)
        ax.set_title(title, fontsize=12, fontweight='bold')
        ax.set_ylabel('Total RDMA Traffic (GiB)', fontsize=10)
        ax.set_xticks(x)
        ax.set_xticklabels(LABELS, rotation=30)
        ax.grid(True, alpha=0.3)
    handles, labels = axes[0, 0].get_legend_handles_labels()
    fig.legend(handles, labels, loc='upper center', ncol=3, frameon=True, fontsize=11, bbox_to_anchor=(0.5, 0.99))
    fig.suptitle('Total RDMA Read + Write Traffic vs. Max mTHP Page Size (50% Local / 50% Remote)', fontsize=14, fontweight='bold', y=1.03)
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    fig.savefig(outdir / 'fig2_rdma_traffic_vs_maxpage.png', dpi=180, bbox_inches='tight')
    plt.close(fig)


def plot_p99(agg, outdir):
    p99_apps = [
        ('rocks', 'RocksDB (Zipf Seek)'),
        ('faiss', 'FAISS (IVF Search)'),
        ('silo', 'Silo (YCSB OLTP)'),
        ('seq', 'Sequential Scan'),
    ]
    fig, axes = plt.subplots(1, 4, figsize=(18, 4.5), sharex=True)
    x = np.arange(len(MAX_PAGES))
    for ax, (app, title) in zip(axes.flat, p99_apps):
        for pol, st in STYLES.items():
            ys = [agg[(app, kb, pol)]['p99_us'] if (app, kb, pol) in agg else np.nan
                  for kb in MAX_PAGES]
            ax.plot(x, ys, **st)
        ax.set_title(title, fontsize=12, fontweight='bold')
        ax.set_ylabel('P99 Latency (us)', fontsize=10)
        ax.set_xticks(x)
        ax.set_xticklabels(LABELS, rotation=30)
        ax.grid(True, alpha=0.3)
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc='upper center', ncol=3, frameon=True, fontsize=11, bbox_to_anchor=(0.5, 1.02))
    fig.suptitle('P99 Latency vs. Max mTHP Page Size (50% Local / 50% Remote)', fontsize=14, fontweight='bold', y=1.10)
    fig.tight_layout(rect=[0, 0, 1, 0.94])
    fig.savefig(outdir / 'fig3_p99_latency_vs_maxpage.png', dpi=180, bbox_inches='tight')
    plt.close(fig)


def plot_split_merge(agg, outdir):
    fig, axes = plt.subplots(2, 3, figsize=(16, 8.5), sharex=True)
    x = np.arange(len(MAX_PAGES))
    w = 0.38
    for ax, (app, title, _, _) in zip(axes.flat, APPS):
        sp = [agg[(app, kb, 'full')]['splits'] if (app, kb, 'full') in agg else 0 for kb in MAX_PAGES]
        mg = [agg[(app, kb, 'full')]['merges'] if (app, kb, 'full') in agg else 0 for kb in MAX_PAGES]
        ax.bar(x - w/2, sp, width=w, label='MGLRU Splits (s1)', color='#ff7f0e')
        ax.bar(x + w/2, mg, width=w, label='khugepaged Recheck Merges', color='#2ca02c')
        ax.set_title(title, fontsize=12, fontweight='bold')
        ax.set_ylabel('Events per Run', fontsize=10)
        ax.set_xticks(x)
        ax.set_xticklabels(LABELS, rotation=30)
        ax.grid(True, axis='y', alpha=0.3)
    handles, labels = axes[0, 0].get_legend_handles_labels()
    fig.legend(handles, labels, loc='upper center', ncol=2, frameon=True, fontsize=11, bbox_to_anchor=(0.5, 0.99))
    fig.suptitle('Full Hermit Dynamic Split & Merge Activity Across Max mTHP Sizes (50% Local / 50% Remote)', fontsize=14, fontweight='bold', y=1.03)
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    fig.savefig(outdir / 'fig4_split_merge_activity.png', dpi=180, bbox_inches='tight')
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('csv_path', type=Path)
    ap.add_argument('outdir', type=Path)
    args = ap.parse_args()
    args.outdir.mkdir(parents=True, exist_ok=True)
    agg = load_data(args.csv_path)
    plot_throughput(agg, args.outdir)
    plot_traffic(agg, args.outdir)
    plot_p99(agg, args.outdir)
    plot_split_merge(agg, args.outdir)
    print('Generated 4 figures in', args.outdir)


if __name__ == '__main__':
    main()
