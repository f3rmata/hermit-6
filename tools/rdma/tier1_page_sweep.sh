# shellcheck shell=bash
# Shared lifecycle for apps with a verified, timed DONE record.
if [[ ${1:-} == --help || ${1:-} == -h ]]; then
  echo "Usage: [MODE=cgroup-hermit PAGE_SIZES_KB='4 64 2048' LOCAL_RATIO_PCT=35] ${0##*/}"
  exit 0
fi
MODE=${MODE:-cgroup-hermit}
RUN_ID=${RUN_ID:-$(date +%Y%m%d-%H%M%S)-$app}
source "$dir/sweep_common.sh"
[[ $MODE == cgroup-hermit ]] || rdma_die 'Tier 1 requires cgroup-hermit'
CGROUP=${PEBS_CGROUP:-/sys/fs/cgroup/hermit-$app}
LOCAL_RATIO_PCT=${LOCAL_RATIO_PCT:-35}
BENCH_CPUS=${BENCH_CPUS:-0-7}
BENCH_REPEATS=${BENCH_REPEATS:-3}
PAGE_SIZES_KB=${PAGE_SIZES_KB:-"4 16 32 64 128 256 512 2048"}
[[ $LOCAL_RATIO_PCT =~ ^[1-9][0-9]?$ && $BENCH_REPEATS =~ ^[1-9][0-9]*$ ]] || rdma_die 'invalid ratio or repeats'
[[ -x ${cmd[0]} ]] || rdma_die "missing executable ${cmd[0]}"
taskset -c "$BENCH_CPUS" true || rdma_die "unavailable CPUs $BENCH_CPUS"
# Allocate adjacent IVF lists and cache blocks on glibc heaps large enough to
# back with any eligible mTHP order. glibc's default 128 KiB top padding
# extends the heap in small increments, constraining the first fault even
# with a 2 MiB ceiling. Reserve VMA space ahead of those first touches.
pid=
owned=0
cleanup() {
  local rc=$?
  if [[ -n $pid ]]; then
    kill -TERM "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  fi
  if ((owned)); then sudo rmdir "$CGROUP" || rc=1; fi
  restore_thp_state
  exit "$rc"
}
wait_record() {
  local record=$1 deadline=$((SECONDS+$2))
  until grep -q "^$record " "$log"; do
    kill -0 "$pid" 2>/dev/null || rdma_die "$app exited before $record; see $log"
    ((SECONDS < deadline)) || rdma_die "timeout waiting for $record; see $log"
    sleep 0.2
  done
}

validate_sweep_host
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
save_thp_state
configure_hermit_mode
prepare_sweep_cgroup
owned=1
mkdir -p "$RESULT_DIR"
csv="$RESULT_DIR/$app-swapio-summary.csv"
printf 'page_kb,order,repeat,mode,resident_mb,limit_mb,%s,run_sec,read_avg_us,read_p95_us,read_p99_us,checksum_errors,total_store_bytes,large_store_pct,total_load_bytes,large_load_pct\n' "$metric" > "$csv"
printf 'workload=%s\nlocal_ratio_pct=%s\nbench_cpus=%s\n' "$app" "$LOCAL_RATIO_PCT" "$BENCH_CPUS" > "$RESULT_DIR/environment.txt"
{ printf 'command='; printf '%q ' "${cmd[@]}"; printf '\n'; } >> "$RESULT_DIR/environment.txt"
for kb in $PAGE_SIZES_KB; do
  order=$(page_order "$kb") || rdma_die "unsupported page ceiling $kb"
  configure_page_size "$kb" || rdma_die "unavailable page ceiling $kb"
  for ((r=1; r<=BENCH_REPEATS; ++r)); do
    cell="$RESULT_DIR/${kb}k/r$r"
    mkdir -p "$cell"
    log="$cell/$app.log"
    : > "$log"
    sudo_write max "$CGROUP/memory.max"
    # Drain stdout outside memory.max. Appending RUN to a reclaimed log page
    # in the worker cgroup otherwise incurs a 4 KiB filesystem read.
    taskset -c "$BENCH_CPUS" bash -c '
      echo $$ | sudo -n tee "$1/cgroup.procs" >/dev/null || exit 1
      shift
      export MALLOC_MMAP_THRESHOLD_=2097152 MALLOC_TOP_PAD_=67108864 MALLOC_ARENA_MAX=4
      exec "$@"
    ' "$app" "$CGROUP" "${cmd[@]}" > >(cat > "$log") 2>&1 &
    pid=$!
    wait_record READY "${READY_TIMEOUT_SEC:-900}"
    enable_benchmark_pebs_pid "$pid"
    require_process_thp_enabled "$pid" "$cell/status-before.txt"
    sudo_cat "/proc/$pid/smaps_rollup" > "$cell/smaps-rollup-before.txt"
    sudo_cat "$CGROUP/memory.stat" > "$cell/memory-stat-before.txt"
    resident_mb=$(( $(sudo_cat "$CGROUP/memory.current") / 1048576 ))
    limit_mb=$(benchmark_memory_limit_mb "$resident_mb" "$LOCAL_RATIO_PCT" 1)
    ((limit_mb < resident_mb)) || rdma_die 'limit must be below measured residency'
    check_swap_capacity "$((resident_mb-limit_mb))"
    wait_for_stores_quiet
    before="$cell/order-before.txt"
    after="$cell/order-after.txt"
    snapshot_sweep_stats "$before"
    sudo_cat "$CGROUP/memory.events" > "$cell/memory-events-before.txt"
    budget=$((limit_mb*1048576))
    sudo_write "$budget" "$CGROUP/memory.max"
    wait_for_stores_quiet
    snapshot_sweep_stats "$after"
    sudo_cat "$CGROUP/memory.events" > "$cell/memory-events-after.txt"
    (( $(memory_event oom_kill) == 0 )) || rdma_die 'OOM during reclaim'
    # Only byte totals and percentages are reported, independent of duration.
    summarize_stores "$before" "$after" 1
    ((total_store_bytes > 0)) || rdma_die 'no Hermit stores'
    snapshot_fixed_memory_budget "$CGROUP" "$cell" before-swapin "$budget"
    sudo_cat "/proc/$pid/io" > "$cell/io-before.txt"
    snapshot_sweep_stats "$cell/order-before-swapin.txt"
    kill -USR2 "$pid"
    wait_record DONE "${RUN_TIMEOUT_SEC:-3600}"
    snapshot_sweep_stats "$cell/order-after-swapin.txt"
    sudo_cat "/proc/$pid/io" > "$cell/io-after.txt"
    if [[ $app == rocksdb-seek ]]; then
      for counter in read_bytes write_bytes; do
        before_io=$(awk -v k="$counter:" '$1 == k { print $2 }' "$cell/io-before.txt")
        after_io=$(awk -v k="$counter:" '$1 == k { print $2 }' "$cell/io-after.txt")
        [[ -n $before_io && $before_io == "$after_io" ]] || rdma_die "disk $counter changed during cached seeks"
      done
    fi
    snapshot_fixed_memory_budget "$CGROUP" "$cell" after-swapin "$budget"
    sudo_cat "$CGROUP/memory.events" > "$cell/memory-events-after-swapin.txt"
    (( $(memory_event oom_kill) == 0 )) || rdma_die 'OOM during benchmark'
    summarize_loads "$cell/order-before-swapin.txt" "$cell/order-after-swapin.txt" 1
    ((total_load_bytes > 0)) || rdma_die 'no Hermit loads'
    values=()
    for name in "$metric" run_sec read_avg_us read_p95_us read_p99_us; do
      value=$(log_field DONE "$name" "$log")
      [[ $value =~ ^[0-9]+([.][0-9]+)?$ ]] || rdma_die "invalid $name in $log"
      values+=("$value")
    done
    [[ $(log_field DONE checksum_errors "$log") == 0 ]] || rdma_die "verification failed; see $log"
    kill -USR2 "$pid"
    wait "$pid" || rdma_die "$app failed; see $log"
    pid=
    join_csv "$kb" "$order" "$r" "$MODE" "$resident_mb" "$limit_mb" "${values[@]}" 0 \
      "$total_store_bytes" "$large_store_pct" "$total_load_bytes" "$large_load_pct" >> "$csv"
    printf '\n' >> "$csv"
    rdma_log "$app ${kb}KiB $metric=${values[0]} large_store_pct=$large_store_pct"
  done
done
