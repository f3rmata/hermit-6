"""Print median throughput at each ceiling and compare the peak to both endpoints."""
import csv
from collections import defaultdict
from pathlib import Path
from statistics import median
import sys


def summarize(folder):
    cells = defaultdict(lambda: defaultdict(list))
    with (folder/'summary.csv').open() as f:
        for row in csv.DictReader(f):
            if row['usable'] == 'True':
                cells[row['suite'], row['case'], row['unit']][int(row['max_page_kb'])].append(float(row['throughput']))
    pages = sorted({p for group in cells.values() for p in group})
    print(folder.name)
    print('suite         case                  unit      ' + ''.join(f'{p:>12}k' for p in pages)
          + '   peak KiB   peak/4k   peak/2048k')
    for (suite, case, unit), group in sorted(cells.items()):
        rates = {p: median(values) for p, values in group.items()}
        peak = max(rates, key=rates.get)
        ratios = [f'{rates[peak]/rates[p]:.2f}x' if p in rates else '-' for p in (4, 2048)]
        print(f'{suite:13} {case:21} {unit:9} ' + ''.join(
            f'{rates[p]:13.5g}' if p in rates else f'{"-":>13}' for p in pages)
              + f' {peak:10} {ratios[0]:>9} {ratios[1]:>12}')


if __name__ == '__main__':
    root = Path(sys.argv[1])
    for path in (root, root/'static-curve', root/'policy-compare'):
        if (path/'summary.csv').exists():
            summarize(path)
