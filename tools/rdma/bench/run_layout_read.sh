#!/usr/bin/env bash
set -euo pipefail

# Run on both nodes, server first. New process, MR and RC QP per pair.
role=${1:?server or client}
cpu=${2:?CPU on mlx5_0 NUMA node}
out=${3:?new output directory}
[[ "$role" = server || "$role" = client ]] || exit 2
mkdir "$out"
for rep in {1..10}; do
    depths=(1 8)
    if (( rep % 2 == 0 )); then depths=(8 1); fi
    for depth in "${depths[@]}"; do
        file="$out/$role-$depth-$rep"
        echo "Starting $role depth=$depth rep=$rep"
        taskset -c "$cpu" ./layout_read "$role" "$depth" "$rep" \
            > "$file.csv" 2> "$file.log" || {
                rc=$?
                cat "$file.log" >&2
                exit "$rc"
            }
        tail -n 1 "$file.log"
        # The next server must own the port before another client connects.
        if [[ "$role" = client ]]; then sleep 0.2; fi
    done
done
