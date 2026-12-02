#!/usr/bin/env bash
# Run the static allocation curve followed by off vs adaptive policy.
set -euo pipefail
dir=$(cd "$(dirname "$0")" && pwd)
out="$HOME/hermit-results/tier1-mthp-$(date +%Y%m%d-%H%M%S)"
steps=all
repeats=3
resume=0
dry=0
static_pages=(4 16 32 64 128 256 512 2048)
policy_pages=(4 16 64 256 2048)
features=(fitpte)
suites=(gapbs-bc gapbs-sssp faiss-ivf rocksdb-seek silo-ycsb)
local_ratio=
die() { echo "$*" >&2; exit 1; }
while (($#)); do
  case "$1" in
    --out) out=$2; shift 2 ;;
    --steps) steps=${2//,/ }; shift 2 ;;
    --resume) resume=1; shift ;;
    --dry-run) dry=1; shift ;;
    --repeats) repeats=$2; shift 2 ;;
    --pages) read -ra static_pages <<< "${2//,/ }"; policy_pages=("${static_pages[@]}"); shift 2 ;;
    --policy-features) read -ra features <<< "${2//,/ }"; shift 2 ;;
    --suites) read -ra suites <<< "${2//,/ }"; shift 2 ;;
    --local-ratio) local_ratio=$2; shift 2 ;;
    --help|-h) echo 'run_tier1_suite.sh [--out DIR] [--steps "static-curve policy-compare"] [--resume] [--dry-run] [--repeats N] [--pages "4 64 ..."] [--policy-features "fitpte ..."] [--suites "rocksdb-seek ..."] [--local-ratio PCT]'; exit ;;
    *) die "unknown option $1" ;;
  esac
done
if [[ -n $local_ratio ]]; then
  [[ $local_ratio =~ ^[1-9][0-9]?$ ]] || die "invalid --local-ratio $local_ratio (must be 1..99)"
fi
[[ $steps != all ]] || steps='static-curve policy-compare'
read -ra selected <<< "$steps"
((${#selected[@]})) || die 'select at least one step'
for step in "${selected[@]}"; do
  [[ $step == static-curve || $step == policy-compare ]] || die "unknown step $step"
done
if ((!dry)); then
  sudo -n true
  mkdir -p "$out/.done"
  exec 9>"$out/.runner.lock"
  flock -n 9 || die "another runner owns $out"
  (while sleep 45; do sudo -n true || exit; done) 9>&- &
  keepalive=$!
  trap 'kill "$keepalive" 2>/dev/null || true' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
fi

for step in "${selected[@]}"; do
  args=(--suites "${suites[@]}" --repeats "$repeats" --adc)
  [[ -z $local_ratio ]] || args+=(--local-ratio "$local_ratio")
  if [[ $step == static-curve ]]; then
    args+=(--off-only --pages "${static_pages[@]}")
  else
    args+=(--skip-static --periods 1999 --policy-features "${features[@]}" --pages "${policy_pages[@]}")
  fi
  destination="$out/$step"
  stamp="$out/.done/$step"
  printf -v settings '%q ' "${args[@]}"
  if ((resume)) && [[ -f $stamp && -f $destination/completion.json ]]; then
    [[ $(cat "$stamp") == "$settings" ]] || die "settings changed for completed $step"
    echo "Skipping completed $step"
    continue
  fi
  echo "$step  $destination"
  if ((dry)); then
    python3 "$dir/pebs/run_workload_matrix.py" "${args[@]}" --dry-run |
      python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["samples"], "cells", sorted({r["case"] for r in d["plan"]}))'
  else
    if ((resume)) && [[ -d $destination ]]; then
      archive=$(mktemp -d "$out/$step.partial.XXXXXX")
      mv "$destination" "$archive/"
    fi
    python3 "$dir/pebs/run_workload_matrix.py" "${args[@]}" --output "$destination"
    printf '%s\n' "$settings" > "$stamp"
  fi
done
if ((!dry)); then
  python3 "$dir/tier1_summary.py" "$out"
fi
