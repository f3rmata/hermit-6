#!/usr/bin/env bash
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
app=faiss-ivf
metric=qps
cmd=("${FAISS_PYTHON:-$HOME/tier1-apps/faiss-venv/bin/python3}" "$dir/faiss_bench.py"
     --index "${FAISS_INDEX:-$HOME/tier1-apps/data/faiss-ivf.index}")
export OPENBLAS_NUM_THREADS=1 FAISS_THREADS=${FAISS_THREADS:-8}
source "$dir/tier1_page_sweep.sh"
