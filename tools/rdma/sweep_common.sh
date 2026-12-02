#!/usr/bin/env bash
# Shared mechanics for page-size sweeps. Workload lifecycle stays in each driver.
# Outputs are consumed by the sourcing drivers.
# shellcheck disable=SC2034
# shellcheck source=common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

THP_ROOT=/sys/kernel/mm/transparent_hugepage
REMOTE_MASK_FILE=/sys/kernel/debug/hermit/remote_order_mask
WR_STATS_FILE=/sys/module/rswap_client/parameters/wr_stats
# The sweep varies an allocation ceiling, not an exact transfer order.
PAGE_SIZE_POLICY=max
QUIET_INTERVAL_SEC=${QUIET_INTERVAL_SEC:-1}
QUIET_SAMPLES=${QUIET_SAMPLES:-3}
QUIET_TIMEOUT_SEC=${QUIET_TIMEOUT_SEC:-120}
RESTORE_THP=${RESTORE_THP:-1}
declare -a thp_files=()
declare -A thp_policy=()

page_order() {
  case "$1" in
    4) printf 0 ;; 16) printf 2 ;; 32) printf 3 ;; 64) printf 4 ;;
    128) printf 5 ;; 256) printf 6 ;; 512) printf 7 ;;
    1024) printf 8 ;; 2048) printf 9 ;; *) return 1 ;;
  esac
}

selected_policy() {
  awk '{ for (i = 1; i <= NF; i++) if ($i ~ /^\[.*\]$/) { gsub(/\[|\]/, "", $i); print $i; exit } }' "$1"
}

snapshot_order_stats() {
  sudo_cat /sys/kernel/debug/hermit/order_stats
}

order_field() {
  local file=$1 order=$2 column=$3
  awk -v o="$order" -v c="$column" 'NR > 1 && $1 == o { print $c; found=1 } END { if (!found) print 0 }' "$file"
}

order_total_stores() {
  snapshot_order_stats | awk 'NR > 1 { total += $3 } END { printf "%d", total }'
}

# Seconds between two `date +%s%N` samples. Protocol bandwidth must pair a
# counter delta with the interval the counters were sampled in; a protocol
# timer (for example the sum of application trial times) excludes work that the
# counter delta includes, such as graph re-verification between trials.
elapsed_seconds() {
  local start=$1 end=$2
  [[ "$start" =~ ^[0-9]+$ ]] && [[ "$end" =~ ^[0-9]+$ ]] || return 1
  [ "$end" -ge "$start" ] || return 1
  awk -v a="$start" -v b="$end" 'BEGIN { printf "%.6f", (b - a) / 1000000000 }'
}

# policy_features ablations shared with the Python matrix runners
# (tools/rdma/pebs/matrix_metrics.py POLICY_MASKS). Other values are raw masks.
policy_mask_of() {
  case "$1" in
    default) printf '0xa3' ;;
    no-pebs) printf '0xa1' ;;
    no-batch) printf '0x83' ;;
    medium-on) printf '0x2a3' ;;
    fitstart-on) printf '0x4a3' ;;
    ptebatch-on) printf '0x8a3' ;;
    fitpte) printf '0xca3' ;;
    fitpte-medium) printf '0xea3' ;;
    split-on) printf '0x10a3' ;;
    split-obs) printf '0x40a3' ;;
    *) printf '%s' "$1" ;;
  esac
}

valid_policy_mask() {
  local value
  if [[ "$1" =~ ^0[xX]0*([0-9a-fA-F]{1,4})$ ]]; then
    value=$((16#${BASH_REMATCH[1]}))
  elif [[ "$1" =~ ^(0|[1-9][0-9]{0,4})$ ]]; then
    value=$1
  else
    return 1
  fi
  # Bits 2–4 and 8 are retired.
  (( (value & ~0x7ee3) == 0 ))
}

# Per-order swap-in cost table (debugfs swapin_cost_stats). Rows are
# "name value"; keep this order stable, it also defines the CSV columns.
COST_STATS_FILE=${COST_STATS_FILE:-/sys/kernel/debug/hermit/swapin_cost_stats}
COST_ENABLE_FILE=${COST_ENABLE_FILE:-/sys/kernel/debug/hermit/swapin_cost_enable}

cost_keys() {
  local order
  for order in $(seq 0 9); do
    printf 'order%s_faults\norder%s_ns\n' "$order" "$order"
  done
  printf 'prefetched_4k\nprefetch_hit_faults\nprefetch_hit_ns\n'
}

cost_stat() {
  awk -v k="$2" '$1 == k { print $2; found = 1 } END { if (!found) print 0 }' "$1"
}

cost_delta() {
  local before after key old new
  before=$1 after=$2 key=$3
  old=$(cost_stat "$before" "$key") || return 1
  new=$(cost_stat "$after" "$key") || return 1
  [[ "$old" =~ ^[0-9]+$ ]] && [[ "$new" =~ ^[0-9]+$ ]] || return 1
  [ "$new" -ge "$old" ] || return 1
  printf '%s' "$(( new - old ))"
}

memory_event() {
  local key=$1
  awk -v key="$key" '$1 == key { print $2; found=1 } END { if (!found) print 0 }' \
    "$CGROUP/memory.events"
}

save_thp_state() {
  local file policy
  for file in "$THP_ROOT/enabled" "$THP_ROOT"/hugepages-*kB/enabled; do
    [ -e "$file" ] || continue
    policy=$(selected_policy "$file")
    [ -n "$policy" ] || rdma_die "cannot read THP policy: $file"
    thp_files+=("$file")
    thp_policy["$file"]=$policy
  done
}

configure_page_size() {
  local kb=$1 file selected size policy
  if [ "$kb" != 4 ]; then
    selected="$THP_ROOT/hugepages-${kb}kB/enabled"
    if [ "$kb" = 2048 ] && [ ! -e "$selected" ]; then
      selected="$THP_ROOT/enabled"
    fi
    [ -e "$selected" ] || return 1
  fi
  # Keep every supported anonymous THP size <= the ceiling eligible. The
  # backend mask and PEBS policy remain owned by Hermit, including at cleanup.
  sudo_write never "$THP_ROOT/enabled" || return 1
  for file in "${thp_files[@]}"; do
    [ "$file" != "$THP_ROOT/enabled" ] || continue
    size=${file%kB/enabled}; size=${size##*hugepages-}
    policy=never
    if (( size >= 16 && size <= kb )); then policy=always; fi
    sudo_write "$policy" "$file" || return 1
  done
  if [ "$kb" = 2048 ]; then
    sudo_write always "$THP_ROOT/enabled" || return 1
  fi
  return 0
}

benchmark_memory_limit_mb() {
  local resident=$1 ratio=$2
  if [ -n "${MEMORY_LIMIT_MB:-}" ]; then
    [[ "$MEMORY_LIMIT_MB" =~ ^[1-9][0-9]*$ ]] || rdma_die "MEMORY_LIMIT_MB must be a positive integer"
    printf '%s\n' "$MEMORY_LIMIT_MB"
  else
    max_int "${3:-256}" "$((resident * ratio / 100))"
  fi
}

require_process_thp_enabled() {
  local pid=$1 output=$2 enabled
  sudo_cat "/proc/$pid/status" > "$output" || \
    rdma_die "cannot read THP status for pid $pid; see $output"
  enabled=$(awk '$1 == "THP_enabled:" { print $2 }' "$output")
  [ "$enabled" = 1 ] || \
    rdma_die "pid $pid has THP_enabled=${enabled:-missing}; process-level THP disable overrides the sweep ceiling; see $output"
}

log_field() {
  local record=$1 key=$2 log=$3
  awk -v record="$record" -v key="$key" '
    $1 == record {
      for (i = 2; i <= NF; i++) {
        split($i, pair, "=")
        if (pair[1] == key)
          value = pair[2]
      }
    }
    END { print value }
  ' "$log"
}

find_redis_server_bin() {
  local bin
  for bin in "${REDIS_SERVER_BIN:-}" "$PWD/redis/src/redis-server" "$HOME/redis/src/redis-server"; do
    if [ -n "$bin" ] && [ -x "$bin" ]; then
      printf '%s' "$bin"
      return 0
    fi
  done
  if command -v redis-server >/dev/null 2>&1; then
    command -v redis-server
    return 0
  fi
  rdma_die "cannot find redis-server; set REDIS_SERVER_BIN=/path/to/redis-server"
}

# Optional initial completion timestamp; updated only when stores change.
wait_for_stores_quiet() {
  local previous current quiet=0 start
  last_change_ns=${1:-0}
  start=$(date +%s)
  previous=$(order_total_stores)
  while [ "$quiet" -lt "$QUIET_SAMPLES" ]; do
    sleep "$QUIET_INTERVAL_SEC"
    current=$(order_total_stores)
    if [ "$current" -eq "$previous" ]; then
      quiet=$((quiet + 1))
    else
      previous=$current
      last_change_ns=$(date +%s%N)
      quiet=0
    fi
    if [ "$quiet" -lt "$QUIET_SAMPLES" ]; then
      [ "$(( $(date +%s) - start ))" -lt "$QUIET_TIMEOUT_SEC" ] || \
        rdma_die "Hermit store counters did not become quiet; stop other swap workloads"
    fi
  done
}

validate_sweep_host() {
  local swap_count mglru
  mglru=$(cat /sys/kernel/mm/lru_gen/enabled) || rdma_die "MGLRU control is unavailable"
  if ! [[ "$mglru" =~ ^0x[0-9a-fA-F]+$ ]] || ! (( mglru & 1 )); then
    rdma_die "Hermit requires MGLRU with the core bit enabled"
  fi
  [ -r /sys/fs/cgroup/cgroup.controllers ] || rdma_die "cgroup v2 is required"
  mount_debugfs_if_needed
  sudo_test -r /sys/kernel/debug/hermit/order_stats || rdma_die "Hermit order_stats is unavailable"
  sudo_test -r "$REMOTE_MASK_FILE" || rdma_die "Hermit remote_order_mask is unavailable"
  sudo_test -r "$WR_STATS_FILE" || rdma_die "RDMA wr_stats is unavailable"
  [ "$(detect_rswap_backend)" = rdma ] || rdma_die "Hermit RDMA backend is not active"
  swap_count=$(awk 'NR > 1 { count++ } END { print count + 0 }' /proc/swaps)
  [ "$swap_count" -eq 1 ] || \
    rdma_die "exactly one active swap device is required; found $swap_count"
  awk 'NR == 2 && $2 == "partition" { ok=1 } END { exit !ok }' /proc/swaps || \
    rdma_die "the active swap area must be a block device, not a swapfile"
  if [ -r /sys/module/zswap/parameters/enabled ] && grep -qi '^Y' /sys/module/zswap/parameters/enabled; then
    rdma_die "zswap is enabled; disable it before measuring RDMA swap-out"
  fi
}

prepare_sweep_cgroup() {
  local existing
  if sudo_test -d "$CGROUP"; then
    existing=$(sudo_cat "$CGROUP/cgroup.procs")
    [ -z "$existing" ] || rdma_die "$CGROUP is busy with PIDs: $existing"
  else
    sudo mkdir "$CGROUP"
  fi
  sudo_write max "$CGROUP/memory.max"
  sudo_write max "$CGROUP/memory.swap.max"
  configure_benchmark_pebs
}

restore_thp_state() {
  local file
  if [ "$RESTORE_THP" = 1 ]; then
    for file in "${thp_files[@]}"; do
      sudo_write "${thp_policy[$file]}" "$file" || true
    done
  fi
}

check_swap_capacity() {
  local required_swap_mb=$1 free_swap_mb
  free_swap_mb=$(awk 'NR > 1 { free += $3 - $4 } END { printf "%d", free / 1024 }' /proc/swaps)
  [ "$free_swap_mb" -ge "$required_swap_mb" ] || \
    rdma_die "only ${free_swap_mb} MiB swap is free; at least ${required_swap_mb} MiB is required"
}

snapshot_sweep_stats() {
  # Take ADC closest to the application, outside the other counter reads.
  if [[ ${PEBS_MATRIX_ADC:-0} = 1 && ${1##*/} = order-after*.txt ]]; then
    sudo_cat /sys/kernel/debug/hermit/adc_stats > "$1.adc"
  fi
  snapshot_order_stats > "$1"
  snapshot_benchmark_pebs "$1.pebs"
  sudo_cat "$WR_STATS_FILE" > "$1.wr"
  if sudo_test -e /sys/kernel/debug/hermit/policy_stats; then
    sudo_cat /sys/kernel/debug/hermit/policy_stats > "$1.policy"
  fi
  cat /proc/vmstat > "$1.vmstat"
  local file
  for file in "${thp_files[@]}"; do
    printf '%s=%s\n' "$file" "$(selected_policy "$file")"
  done > "$1.thp"
  for file in /sys/kernel/mm/lru_gen/enabled /sys/kernel/mm/lru_gen/min_ttl_ms; do
    [ ! -r "$file" ] || printf '%s=%s\n' "$file" "$(cat "$file")"
  done > "$1.mglru"
  if [[ ${PEBS_MATRIX_ADC:-0} = 1 && ${1##*/} = order-before*.txt ]]; then
    sudo_cat /sys/kernel/debug/hermit/adc_stats > "$1.adc"
  fi
}

# order_stats measures folio requests, not actual WRs. Keep the historical
# fallback-adjusted large-byte estimate and CSV units identical across sweeps.
order_metrics() {
  local before=$1 after=$2 column=$3 duration=$4 units=${5:-1}
  awk -v before="$before" -v column="$column" -v duration="$duration" -v units="$units" '
    FILENAME == before && FNR > 1 { b[$1]=$column; fb[$1]=$5; next }
    FILENAME != before && FNR > 1 {
      d=$column-b[$1]; f=$5-fb[$1];
      if (f < 0) f=0; if (f > d) f=d;
      requests += d; total += d*$2; if ($1 > 0) large += (d-f)*$2
    }
    END {
      pct=total ? 100*large/total : 0;
      printf "%.0f,%.0f,%.3f,%.6f,%.0f\n", total, large, pct,
             (duration > 0 ? total / 1073741824 / (duration / units) : 0), requests
    }' "$before" "$after"
}

summarize_stores() {
  local metrics
  metrics=$(order_metrics "$1" "$2" 3 "$3" 1000) || return
  IFS=, read -r total_store_bytes large_store_bytes large_store_pct protocol_gib_per_sec _ <<< "$metrics"
}

summarize_loads() {
  local metrics
  metrics=$(order_metrics "$1" "$2" 4 "$3") || return
  IFS=, read -r total_load_bytes large_load_bytes large_load_pct load_protocol_gib_per_sec backend_loads_delta <<< "$metrics"
}
