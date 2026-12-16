#!/usr/bin/env python3
"""Validate DNet layout_read CSVs and summarize at the independent-run level."""
import csv
import math
import statistics as stats
import sys
from pathlib import Path


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def read_run(root, depth, rep):
    path = root / f"client-{depth}-{rep}.csv"
    groups = {}
    positions = {}
    with path.open() as f:
        for row in csv.DictReader(f):
            seg, mode = int(row["segments"]), row["mode"]
            key = seg, mode
            require(seg in (1, 2, 8) and mode in ("pages", "runs", "whole"), row)
            wr = {"pages": 8, "runs": seg, "whole": 1}[mode]
            require(int(row["depth"]) == depth and int(row["rep"]) == rep, row)
            require(int(row["wr"]) == wr and int(row["bytes"]) ==
                    (65536 if mode == "whole" else 32768), row)
            pos = int(row["position"])
            require(positions.setdefault(key, pos) == pos, row)
            samples = groups.setdefault(key, [])
            cq, ready = int(row["cq_ns"]), int(row["ready_ns"])
            require(int(row["sample"]) == len(samples) and 0 < cq <= ready, row)
            require(mode == "whole" or cq == ready, row)
            samples.append((cq, ready))
    require(len(groups) == 9 and sorted(positions.values()) == list(range(9)), path)
    for key, samples in groups.items():
        require(len(samples) == 4096, (path, key, len(samples)))
        metrics = []
        for values in zip(*samples):
            v = sorted(values)
            metrics.extend(v[math.ceil(len(v) * p) - 1] / 1000 for p in (0.5, 0.99))
        yield key, metrics


def main(root):
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(["depth", "segments", "mode", "n", "cq_p50_us", "cq_p99_us",
                     "ready_p50_us", "ready_p99_us", "runs_over_mode_ready_p50",
                     "faster_than_runs"])
    for depth in (1, 8):
        runs = [dict(read_run(root, depth, rep)) for rep in range(1, 11)]
        for seg in (1, 2, 8):
            for mode in ("pages", "runs", "whole"):
                medians = [stats.median(col) for col in zip(*(r[seg, mode] for r in runs))]
                ratios = [r[seg, "runs"][2] / r[seg, mode][2] for r in runs]
                writer.writerow([depth, seg, mode, len(runs),
                                 *(f"{m:.4f}" for m in medians),
                                 f"{stats.median(ratios):.4f}", sum(x > 1 for x in ratios)])


if __name__ == "__main__":
    main(Path(sys.argv[1]))
