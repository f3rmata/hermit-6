#!/usr/bin/env bash
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
app=silo-ycsb
metric=ops_per_sec
cmd=("${SILO_BIN:-$HOME/tier1-apps/bin/silo-dbtest}" --bench ycsb --db-type ndb-proto2
     --num-threads "${SILO_THREADS:-8}" --scale-factor "${SILO_SCALE:-6144}"
     --runtime "${SILO_SECONDS:-20}" --bench-opts "--workload-mix 5,0,0,95")
source "$dir/tier1_page_sweep.sh"
