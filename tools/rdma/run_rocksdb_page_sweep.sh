#!/usr/bin/env bash
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
app=rocksdb-seek
metric=ops_per_sec
cmd=("${ROCKSDB_BIN:-$HOME/tier1-apps/bin/rocksdb_hermit_bench}" --run
     "${ROCKSDB_DB:-$HOME/tier1-apps/data/rocksdb-db}")
source "$dir/tier1_page_sweep.sh"
