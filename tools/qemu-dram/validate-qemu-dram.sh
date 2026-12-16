#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR=$(realpath "$(dirname "$0")")
HERMIT_DIR=$(realpath "$SCRIPT_DIR/../..")
KERNEL_TREE=$(realpath "$HERMIT_DIR/linux-stable")
REMOTESWAP_CLIENT_DIR=$(realpath "$HERMIT_DIR/remoteswap/client")
WORK_DIR=${WORK_DIR:-"$SCRIPT_DIR/_work"}
INITRAMFS_DIR="$WORK_DIR/initramfs"
LOG_FILE="$WORK_DIR/qemu.log"
SERIAL_LOG="$WORK_DIR/guest-serial.log"
QEMU_BIN=${QEMU_BIN:-qemu-system-x86_64}
QEMU_ACCEL=${QEMU_ACCEL:-kvm}
QEMU_CPU=${QEMU_CPU:-host}
TIMEOUT_SEC=${TIMEOUT_SEC:-60}
SMP=${SMP:-4}
GUEST_RAM_MB=${GUEST_RAM_MB:-4096}
RSWAP_MEM_GB=${RSWAP_MEM_GB:-1}
RSWAP_MODULE_ARGS=${RSWAP_MODULE_ARGS:-}
SWAP_MB=${SWAP_MB:-1024}
MEMHOG_MB=${MEMHOG_MB:-1600}
TMPFS_FILL_MB=${TMPFS_FILL_MB:-400}
SKIP_BUILD=${SKIP_BUILD:-0}
BYPASS_SWAPCACHE=${BYPASS_SWAPCACHE:-Y}
LAZY_POLL=${LAZY_POLL:-N}
RECLAIM_MODE=${RECLAIM_MODE:-}
RECLAIM_HEADROOM_PAGES=${RECLAIM_HEADROOM_PAGES:-}
REMOTE_ORDER_MASK=${REMOTE_ORDER_MASK:-0x1}
THP_SIZE_KB=${THP_SIZE_KB:-0}
MEMHOG_READY_TIMEOUT_SEC=${MEMHOG_READY_TIMEOUT_SEC:-180}
# Empty VA_RESERVE_PAGES leaves the VA-window remote reservation off.
VA_RESERVE_PAGES=${VA_RESERVE_PAGES:-}
VA_RESERVE_WINDOW_ORDER=${VA_RESERVE_WINDOW_ORDER:-2}
VA_RESERVE_MS=${VA_RESERVE_MS:-1000}

default_sthd_cnt=$SMP
if [ "$default_sthd_cnt" -gt 4 ]; then
    default_sthd_cnt=4
fi
STHD_CNT=${STHD_CNT:-$default_sthd_cnt}

KERNEL_IMAGE="$KERNEL_TREE/arch/x86/boot/bzImage"
BRD_MODULE="$KERNEL_TREE/drivers/block/brd.ko"
RSWAP_CLIENT_MODULE="$REMOTESWAP_CLIENT_DIR/rswap-client.ko"
MEMHOG_BIN="$WORK_DIR/memhog"
SWAP_STATS_BIN="$WORK_DIR/hermit_swap_stats"
INITRAMFS_IMAGE="$WORK_DIR/initramfs.cpio.gz"

require_file() {
    local path=$1

    if [ ! -e "$path" ]; then
        echo "missing required file: $path" >&2
        exit 1
    fi
}

check_numeric_constraints() {
    if [ "$SWAP_MB" -gt $((RSWAP_MEM_GB * 1024)) ]; then
        echo "SWAP_MB ($SWAP_MB) must not exceed RSWAP_MEM_GB * 1024 ($((RSWAP_MEM_GB * 1024)))" >&2
        exit 1
    fi
}

copy_busybox_deps() {
    local target_root=$1
    local dep

    cp "$(command -v busybox)" "$target_root/bin/busybox"
    while read -r dep; do
        [ -n "$dep" ] || continue
        mkdir -p "$target_root$(dirname "$dep")"
        cp "$dep" "$target_root$dep"
    done < <(ldd "$(command -v busybox)" | awk '{print $3}' | grep '^/' ; echo /lib64/ld-linux-x86-64.so.2)
}

link_busybox_applets() {
    local target_root=$1
    local applet

    for applet in sh mount mkdir cat grep awk mdev insmod mkswap swapon free dmesg poweroff sleep ls dd kill rm sync; do
        ln -sf /bin/busybox "$target_root/bin/$applet"
    done
}

check_artifacts() {
    require_file "$KERNEL_IMAGE"
    require_file "$BRD_MODULE"
    require_file "$RSWAP_CLIENT_MODULE"
    require_file "$MEMHOG_BIN"
    require_file "$SWAP_STATS_BIN"
}

build_initramfs() {
    rm -rf "$INITRAMFS_DIR"
    mkdir -p "$INITRAMFS_DIR"/{bin,dev,etc,lib64,mnt,proc,sys,tmp}

    copy_busybox_deps "$INITRAMFS_DIR"
    link_busybox_applets "$INITRAMFS_DIR"

    cp "$MEMHOG_BIN" "$INITRAMFS_DIR/bin/memhog"
    cp "$SWAP_STATS_BIN" "$INITRAMFS_DIR/bin/hermit_swap_stats"
    cp "$BRD_MODULE" "$INITRAMFS_DIR/brd.ko"
    cp "$RSWAP_CLIENT_MODULE" "$INITRAMFS_DIR/rswap-client.ko"

    cat > "$INITRAMFS_DIR/init" <<EOF
#!/bin/sh
set -eu

export PATH=/bin

now_ms() {
    awk '{ printf "%d\n", \$1 * 1000 }' /proc/uptime
}

log_timing() {
    echo "TIMING: step=\$1 start_ms=\$2 end_ms=\$3 delta_ms=\$((\$3 - \$2)) \$4"
}

run_step() {
    step_name=\$1
    shift
    step_start=\$(now_ms)
    if "\$@"; then
        step_rc=0
    else
        step_rc=\$?
    fi
    step_end=\$(now_ms)
    log_timing "\$step_name" "\$step_start" "\$step_end" "rc=\$step_rc"
    return "\$step_rc"
}

capture_dmesg() {
    dmesg > "\$1"
}

emit_new_hermit_dmesg() {
    label=\$1
    before_log=\$2
    after_log=\$3
    before_lines=\$(awk 'END { print NR + 0 }' "\$before_log")

    awk -v start="\$before_lines" 'NR > start { print }' "\$after_log" \
        | grep -E 'major swap duration|minor swap duration|swap-out   duration|non-swap   duration|RDMA read  latency|RDMA write latency|check references|reverse mapping|hermit check refs|hermit rmapping|TLB flush dirty|TLB flush          |Poll wait|Poll All|Demand|Prefetch|HitOnCache|TotalSwapOut|TotalReclaim|BatchReclaim|HermitSwapOut|HermitIsoVpages|HermitIsoVaddrs|HermitReclaim|Optimisic Faild|Major   SPF|Minor   SPF|Swapout SPF|Hmt out SPF' \
        | while IFS= read -r line; do
            [ -n "\$line" ] || continue
            echo "HERMIT_DMESG: label=\$label line=\$line"
        done || true
}

read_rswap_dram_counter() {
    counter_name=\$1
    counter_path="/sys/kernel/debug/rswap_dram/\$counter_name"

    if [ -r "\$counter_path" ]; then
        cat "\$counter_path"
    else
        echo 0
    fi
}

dump_rswap_dram_stats() {
    label=\$1
    stores=\$(read_rswap_dram_counter stores)
    loads=\$(read_rswap_dram_counter loads)
    load_misses=\$(read_rswap_dram_counter load_misses)
    errors=\$(read_rswap_dram_counter errors)

    echo "RSWAP_DRAM_STATS: label=\$label stores=\$stores loads=\$loads load_misses=\$load_misses errors=\$errors"
}

dump_hermit_order_stats() {
    label=\$1
    stats=/sys/kernel/debug/hermit/order_stats

    [ -r "\$stats" ] || return 0
    while IFS= read -r line; do
        echo "HERMIT_ORDER_STATS: label=\$label \$line"
    done < "\$stats"
}

read_hermit_order_counter() {
    size_bytes=\$1
    column=\$2
    awk -v size="\$size_bytes" -v field="\$column" \
        '\$2 == size { print \$field }' \
        /sys/kernel/debug/hermit/order_stats
}

read_vmstat_counter() {
    counter_name=\$1
    awk -v key="\$counter_name" '\$1 == key { print \$2; found = 1 } END { if (!found) print 0 }' /proc/vmstat
}

dump_swap_vmstat() {
    label=\$1
    pswpin=\$(read_vmstat_counter pswpin)
    pswpout=\$(read_vmstat_counter pswpout)

    echo "SWAP_VMSTAT: label=\$label pswpin=\$pswpin pswpout=\$pswpout"
}

read_ramdisk_write_sectors() {
    if [ -r /sys/block/ram0/stat ]; then
        awk '{ print \$7 }' /sys/block/ram0/stat
    else
        echo 0
    fi
}

emit_validation_check() {
    name=\$1
    lhs=\$2
    op=\$3
    rhs=\$4
    result=fail

    case "\$op" in
        gt)
            if [ "\$lhs" -gt "\$rhs" ]; then
                result=pass
            fi
            ;;
        eq)
            if [ "\$lhs" -eq "\$rhs" ]; then
                result=pass
            fi
            ;;
        *)
            result=fail
            ;;
    esac

    echo "VALIDATION_CHECK: name=\$name lhs=\$lhs op=\$op rhs=\$rhs result=\$result"
    [ "\$result" = "pass" ]
}

wait_for_memhog_ready() {
    memhog_pid=\$1
    ready_file=\$2
    timeout_sec=\$3
    start_ms=\$(now_ms)
    timeout_ms=\$((timeout_sec * 1000))

    while [ ! -e "\$ready_file" ]; do
        if ! kill -0 "\$memhog_pid" 2>/dev/null; then
            echo "MEMHOG_STATE: wait_failed pid=\$memhog_pid reason=exited_before_ready"
            return 1
        fi

        now=\$(now_ms)
        if [ \$((now - start_ms)) -ge "\$timeout_ms" ]; then
            echo "MEMHOG_STATE: wait_failed pid=\$memhog_pid reason=timeout timeout_sec=\$timeout_sec"
            return 1
        fi

        sleep 1
    done

    echo "MEMHOG_STATE: ready pid=\$memhog_pid file=\$ready_file"
    return 0
}

set_hermit_flag() {
    key=\$1
    value=\$2
    path="/sys/kernel/debug/hermit/\$key"

    if [ -w "\$path" ]; then
        if printf '%s' "\$value" > "\$path"; then
            echo "HERMIT_CONFIG: key=\$key value=\$value status=ok"
        else
            echo "HERMIT_CONFIG: key=\$key value=\$value status=write_failed"
        fi
    else
        echo "HERMIT_CONFIG: key=\$key value=\$value status=unavailable"
    fi
}

configure_hermit() {
    set_hermit_flag vaddr_swapout Y
    set_hermit_flag batch_swapout Y
    set_hermit_flag batch_io Y
    set_hermit_flag bypass_swapcache $BYPASS_SWAPCACHE
    set_hermit_flag speculative_io Y
    set_hermit_flag speculative_lock Y
    set_hermit_flag lazy_poll $LAZY_POLL
    set_hermit_flag apt_reclaim Y
    set_hermit_flag sthd_cnt $STHD_CNT
    if [ -n "$RECLAIM_MODE" ]; then
        set_hermit_flag reclaim_mode $RECLAIM_MODE
    fi
    if [ -n "$RECLAIM_HEADROOM_PAGES" ]; then
        set_hermit_flag reclaim_headroom_pages $RECLAIM_HEADROOM_PAGES
    fi
    set_hermit_flag remote_order_mask $REMOTE_ORDER_MASK
}

check_pebs_ring() {
    if [ ! -e /sys/kernel/debug/hermit/pebs_ring_test ]; then
        echo "PEBS_RING: absent"
        return 0
    fi
    ring_result=\$(cat /sys/kernel/debug/hermit/pebs_ring_test)
    echo "PEBS_RING: status=\$ring_result"
    [ "\$ring_result" = pass ]
}

verify_remote_order_mask() {
    requested=$REMOTE_ORDER_MASK
    probe=0x11
    remote=/sys/kernel/debug/hermit/remote_order_mask
    effective=/sys/kernel/debug/hermit/effective_order_mask

    [ -r "\$remote" ] && [ -w "\$remote" ] && [ -r "\$effective" ] || {
        echo "HERMIT_ORDER_MASK: status=unavailable"
        return 1
    }
    if [ "\$requested" = "\$probe" ]; then
        probe=0x1
    fi

    printf '%s' "\$probe" > "\$remote" || return 1
    observed_probe=\$(cat "\$remote")
    printf '%s' "\$requested" > "\$remote" || return 1
    observed_remote=\$(cat "\$remote")
    observed_effective=\$(cat "\$effective")
    echo "HERMIT_ORDER_MASK: requested=\$requested probe=\$observed_probe remote=\$observed_remote effective=\$observed_effective status=checked"

    [ \$((observed_probe)) -eq \$((probe)) ] &&
        [ \$((observed_remote)) -eq \$((requested)) ] &&
        [ \$((observed_effective)) -eq 1 ]
}

# Per-order swap-in cost instrumentation: prove both debugfs nodes exist, that
# the static-key toggle round-trips, and that the table has the documented rows.
configure_swapin_cost() {
    stats=/sys/kernel/debug/hermit/swapin_cost_stats
    enable=/sys/kernel/debug/hermit/swapin_cost_enable

    if [ ! -r "\$stats" ] || [ ! -w "\$enable" ]; then
        echo "SWAPIN_COST: status=unavailable"
        return 0
    fi
    printf '%s' 0 > "\$enable" || return 1
    [ "\$(cat "\$enable")" -eq 0 ] || return 1
    keys=\$(grep -c '^order[0-9]*_faults \|^order[0-9]*_ns ' "\$stats")
    prefetch=\$(grep -c '^prefetch' "\$stats")
    printf '%s' 1 > "\$enable" || return 1
    enabled=\$(awk '\$1 == "enabled" { print \$2 }' "\$stats")
    echo "SWAPIN_COST: status=checked enabled=\$enabled order_rows=\$keys prefetch_rows=\$prefetch"
    if [ "\$prefetch" -eq 0 ]; then
        # This tree's swapin_cost_stats has no prefetch rows at all.
        [ "\$enabled" = 1 ] && [ "\$keys" -eq 20 ]
    else
        [ "\$enabled" = 1 ] && [ "\$keys" -eq 20 ] && [ "\$prefetch" -eq 3 ]
    fi
}

# Phase C fit-sized first batches and batch PTE install: both bits are off in
# the default mask. Turn them on for the whole run, together with the policy
# mode they belong to (pebs_enabled/pebs_all/pebs_mode), so the SG batch and its
# PTE installs run against real swap-ins instead of the native path. The
# confidence threshold is lowered because the smoke only has a few hundred
# sequential runs. The DRAM backend is order-0, so the 4 KiB SG batch is the
# path under test here.
configure_policy_ptebatch() {
    stats=/sys/kernel/debug/hermit/policy_stats
    features=/sys/kernel/debug/hermit/policy_features
    stable=/sys/kernel/debug/hermit/policy_fitstart_stable

    if [ ! -r "\$stats" ] || [ ! -w "\$features" ] || [ ! -r "\$stable" ]; then
        echo "POLICY_PTEBATCH: status=unavailable"
        return 0
    fi
    mask=\$(cat "\$features")
    rows=\$(grep -c '^fitstart_batches \|^fitstart_pages \|^ptebatch_installed \|^ptebatch_skipped ' "\$stats")
    # The policy only runs in =policy= mode for mms selected by pebs_all or the
    # per-pid interface; the swap-in batch these bits extend is policy-only.
    printf '%s' 1 > /sys/kernel/debug/hermit/pebs_enabled || return 1
    printf '%s' 1 > /sys/kernel/debug/hermit/pebs_all || return 1
    printf '%s' 1 > /sys/kernel/debug/hermit/pebs_mode || return 1
    printf '%s' "\$((mask | 0xc00))" > "\$features" || return 1
    printf '%s' 1 > "\$stable" || return 1
    after=\$(cat "\$features")
    count=\$(awk '\$1 == "ptebatch_installed" { print \$2 }' "\$stats")
    skip=\$(awk '\$1 == "ptebatch_skipped" { print \$2 }' "\$stats")
    echo "POLICY_PTEBATCH: status=checked before=\$mask after=\$after rows=\$rows stable=\$(cat "\$stable") mode=\$(cat /sys/kernel/debug/hermit/pebs_mode) enabled=\$(cat /sys/kernel/debug/hermit/pebs_enabled) installed=\$count skipped=\$skip"
    [ "\$rows" -eq 4 ] && [ "\$((after & 0xc00))" -eq 3072 ] &&
        [ "\$(cat /sys/kernel/debug/hermit/pebs_mode)" -eq 1 ]
}

# Appended Phase C counters after the reload: how many batches started at the
# learned length and how many prefetched pages became PTEs instead of faults.
dump_policy_ptebatch() {
    stats=/sys/kernel/debug/hermit/policy_stats
    label=\${1:-after_reload}

    [ -r "\$stats" ] || return 0
    batches=\$(awk '\$1 == "fitstart_batches" { print \$2 }' "\$stats")
    pages=\$(awk '\$1 == "fitstart_pages" { print \$2 }' "\$stats")
    installed=\$(awk '\$1 == "ptebatch_installed" { print \$2 }' "\$stats")
    skipped=\$(awk '\$1 == "ptebatch_skipped" { print \$2 }' "\$stats")
    predicted=\$(awk '\$1 == "predicted_4k" { print \$2 }' "\$stats")
    refault=\$(awk '\$1 == "refault_4k" { print \$2 }' "\$stats")
    capped=\$(awk '\$1 == "capped_batches" { print \$2 }' "\$stats")
    evictions=\$(awk '\$1 == "stream_evictions" { print \$2 }' "\$stats")
    echo "POLICY_PTEBATCH: label=\$label batches=\$batches pages=\$pages installed=\$installed skipped=\$skipped predicted=\$predicted refault=\$refault capped=\$capped stream_evictions=\$evictions"
}

# Optional VA-window remote reservation: order-0 stores of one VA window take
# adjacent remote offsets while the reservation is alive. Off unless asked for.
configure_va_reserve() {
    base=/sys/kernel/debug/hermit
    if [ -z "$VA_RESERVE_PAGES" ]; then
        echo "VA_RESERVE: status=off"
        return 0
    fi
    if [ ! -w "\$base/va_reserve_pages" ]; then
        echo "VA_RESERVE: status=unavailable"
        return 0
    fi
    printf '%s' "$VA_RESERVE_WINDOW_ORDER" > "\$base/va_reserve_window_order" || return 1
    printf '%s' "$VA_RESERVE_MS" > "\$base/va_reserve_ms" || return 1
    printf '%s' "$VA_RESERVE_PAGES" > "\$base/va_reserve_pages" || return 1
    echo "VA_RESERVE: status=checked pages=\$(cat "\$base/va_reserve_pages") window_order=\$(cat "\$base/va_reserve_window_order") ms=\$(cat "\$base/va_reserve_ms")"
}

dump_va_reserve() {
    label=\${1:-after_reload}
    [ -r /sys/kernel/debug/hermit/va_reserve_stats ] || return 0
    echo "VA_RESERVE_STATS: label=\$label \$(tr '\n' ' ' < /sys/kernel/debug/hermit/va_reserve_stats)"
}

# Phase B fit-driven medium orders: the ablation bit is off in the default mask,
# both tunables exist, and policy_stats carries the appended fields. The DRAM
# backend is order-0 only, so the bit is left off and no medium read is expected.
configure_policy_medium() {
    stats=/sys/kernel/debug/hermit/policy_stats
    features=/sys/kernel/debug/hermit/policy_features
    ceiling=/sys/kernel/debug/hermit/policy_medium_max_order
    repeat=/sys/kernel/debug/hermit/policy_medium_stable

    if [ ! -r "\$stats" ] || [ ! -w "\$features" ] ||
       [ ! -r "\$ceiling" ] || [ ! -r "\$repeat" ]; then
        echo "POLICY_MEDIUM: status=unavailable"
        return 0
    fi
    mask=\$(cat "\$features")
    suggested=\$(awk '\$1 == "medium_suggested" { print \$2 }' "\$stats")
    orders=\$(grep -c '^medium_used_order[0-9][0-9]* ' "\$stats")
    fallbacks=\$(grep -c '^medium_fallback_' "\$stats")
    echo "POLICY_MEDIUM: status=checked features=\$mask suggested=\$suggested order_rows=\$orders fallback_rows=\$fallbacks max_order=\$(cat "\$ceiling") stable=\$(cat "\$repeat")"
    [ "\$orders" -eq 8 ] && [ "\$fallbacks" -eq 2 ] &&
        [ "\$(cat "\$ceiling")" -eq 4 ] && [ "\$(cat "\$repeat")" -eq 3 ] &&
        [ \$((mask & 0x200)) -eq 0 ]
}

# Phase D PEBS-guided split of resident large folios: the bit is off in the
# default mask. The DRAM backend is order-0 only, so no 2 MiB folio exists and
# no split can happen here; this checks the interface and that the bit is
# inert. The heat histogram is fed by hermit_pebsd from load+store samples.
configure_policy_split() {
    stats=/sys/kernel/debug/hermit/policy_stats
    features=/sys/kernel/debug/hermit/policy_features
    heat=/sys/kernel/debug/hermit/pebs_heat_ms
    rate=/sys/kernel/debug/hermit/policy_split_rate

    if [ ! -r "\$stats" ] || [ ! -w "\$features" ] || [ ! -r "\$heat" ] ||
       [ ! -r "\$rate" ]; then
        echo "POLICY_SPLIT: status=unavailable"
        return 0
    fi
    mask=\$(cat "\$features")
    rows=\$(grep -c '^split_' "\$stats")
    skipped=\$(grep -c '^split_skipped_reason_' "\$stats")
    done=\$(grep -c '^split_done_order[0-9][0-9]* ' "\$stats")
    printf '%s' "\$((mask | 0x1000))" > "\$features" || return 1
    after=\$(cat "\$features")
    echo "POLICY_SPLIT: status=checked before=\$mask after=\$after rows=\$rows skip_rows=\$skipped order_rows=\$done heat_ms=\$(cat "\$heat") rate=\$(cat "\$rate") mode=\$(cat /sys/kernel/debug/hermit/pebs_mode)"
    [ "\$rows" -eq 27 ] && [ "\$skipped" -eq 13 ] && [ "\$done" -eq 10 ] &&
        [ "\$((after & 0x1000))" -eq 4096 ] && [ "\$(cat "\$heat")" -eq 1000 ]
}

# Appended Phase D counters after the reload. No large anonymous folio exists
# with an order-0 backend, so "candidates=0" is the expected picture.
dump_policy_split() {
    stats=/sys/kernel/debug/hermit/policy_stats
    label=\${1:-after_reload}

    [ -r "\$stats" ] || return 0
    candidates=\$(awk '\$1 == "split_candidates" { print \$2 }' "\$stats")
    attempts=\$(awk '\$1 == "split_attempts" { print \$2 }' "\$stats")
    pages=\$(awk '\$1 == "split_pages" { print \$2 }' "\$stats")
    failures=\$(awk '\$1 == "split_failures" { print \$2 }' "\$stats")
    unknown=\$(awk '\$1 == "split_skipped_reason_unknown" { print \$2 }' "\$stats")
    echo "POLICY_SPLIT: label=\$label candidates=\$candidates attempts=\$attempts pages=\$pages failures=\$failures skipped_unknown=\$unknown"
}

configure_thp() {
    [ "$THP_SIZE_KB" -gt 0 ] || return 0

    for enabled in /sys/kernel/mm/transparent_hugepage/hugepages-*kB/enabled; do
        [ -w "\$enabled" ] && echo never > "\$enabled"
    done
    selected="/sys/kernel/mm/transparent_hugepage/hugepages-${THP_SIZE_KB}kB/enabled"
    if [ ! -w "\$selected" ]; then
        echo "THP_CONFIG: size_kb=$THP_SIZE_KB status=unavailable"
        return 1
    fi
    echo always > "\$selected"
    echo "THP_CONFIG: size_kb=$THP_SIZE_KB status=ok"
}

dump_thp_stats() {
    label=\$1
    [ "$THP_SIZE_KB" -gt 0 ] || return 0
    stats="/sys/kernel/mm/transparent_hugepage/hugepages-${THP_SIZE_KB}kB/stats"
    for counter in anon_fault_alloc nr_anon split split_failed swpout swpout_fallback; do
        [ -r "\$stats/\$counter" ] || continue
        value=\$(cat "\$stats/\$counter")
        echo "THP_STATS: label=\$label size_kb=$THP_SIZE_KB counter=\$counter value=\$value"
    done
}

ln -sf /proc/mounts /etc/mtab

mount -t proc none /proc
mount -t sysfs none /sys
mount -t devtmpfs none /dev
if [ -w /proc/sys/kernel/hotplug ]; then
    echo /bin/mdev > /proc/sys/kernel/hotplug
else
    echo "INITRAMFS: kernel hotplug helper unavailable; using mdev -s only"
fi
mdev -s
mount -t debugfs none /sys/kernel/debug

run_step check_pebs_ring check_pebs_ring || {
    echo "VALIDATION: FAIL"
    poweroff -f
}

echo 100 > /proc/sys/vm/swappiness

boot_start_ms=\$(now_ms)

run_step load_brd insmod /brd.ko rd_nr=1 rd_size=$((SWAP_MB * 1024))
run_step wait_brd sleep 1
mdev -s
run_step mkswap_ramdisk mkswap /dev/ram0
run_step swapon_ramdisk swapon /dev/ram0

run_step load_rswap_client insmod /rswap-client.ko rmsize=$RSWAP_MEM_GB $RSWAP_MODULE_ARGS
run_step configure_hermit configure_hermit
run_step configure_va_reserve configure_va_reserve
run_step configure_swapin_cost configure_swapin_cost
run_step configure_policy_medium configure_policy_medium
run_step configure_policy_ptebatch configure_policy_ptebatch
run_step configure_policy_split configure_policy_split
run_step verify_remote_order_mask verify_remote_order_mask
run_step configure_thp configure_thp
run_step reset_hermit_stats /bin/hermit_swap_stats reset boot
dump_swap_vmstat boot
PSWPIN_BOOT=\$(read_vmstat_counter pswpin)
PSWPOUT_BOOT=\$(read_vmstat_counter pswpout)
RAMDISK_WRITE_SECTORS_BOOT=\$(read_ramdisk_write_sectors)

mkdir -p /mnt
run_step mount_tmpfs mount -t tmpfs -o size=${TMPFS_FILL_MB}M tmpfs /mnt

memhog_spawn_start=\$(now_ms)
MEMHOG_READY_FILE=/tmp/memhog.ready /bin/memhog $MEMHOG_MB reload-on-signal &
MEMHOG_PID=\$!
memhog_spawn_end=\$(now_ms)
log_timing memhog_spawn "\$memhog_spawn_start" "\$memhog_spawn_end" "pid=\$MEMHOG_PID"

if ! run_step wait_memhog_ready wait_for_memhog_ready "\$MEMHOG_PID" /tmp/memhog.ready $MEMHOG_READY_TIMEOUT_SEC; then
    echo "VALIDATION: FAIL"
    poweroff -f
fi
dump_thp_stats after_memhog

dd_start=\$(now_ms)
dd if=/dev/zero of=/mnt/fill bs=1M count=$TMPFS_FILL_MB || true
sync
dd_end=\$(now_ms)
log_timing tmpfs_fill "\$dd_start" "\$dd_end" "count_mb=$TMPFS_FILL_MB"

run_step drop_tmpfs_fill rm -f /mnt/fill
run_step settle_after_pressure sleep 2

RSWAP_STORES_BEFORE=\$(read_rswap_dram_counter stores)
RSWAP_LOADS_BEFORE=\$(read_rswap_dram_counter loads)
RSWAP_ERRORS_BEFORE=\$(read_rswap_dram_counter errors)
if [ "$THP_SIZE_KB" -gt 0 ]; then
    LARGE_STORES_BEFORE=\$(read_hermit_order_counter $((THP_SIZE_KB * 1024)) 3)
    LARGE_FALLBACKS_BEFORE=\$(read_hermit_order_counter $((THP_SIZE_KB * 1024)) 5)
else
    LARGE_STORES_BEFORE=0
    LARGE_FALLBACKS_BEFORE=0
fi
PSWPIN_BEFORE=\$(read_vmstat_counter pswpin)
PSWPOUT_BEFORE=\$(read_vmstat_counter pswpout)
echo "VALIDATION_SNAPSHOT: label=before_reload stores=\$RSWAP_STORES_BEFORE loads=\$RSWAP_LOADS_BEFORE errors=\$RSWAP_ERRORS_BEFORE pswpin=\$PSWPIN_BEFORE pswpout=\$PSWPOUT_BEFORE"

dump_rswap_dram_stats before_reload
dump_thp_stats before_reload
dump_hermit_order_stats before_reload
dump_swap_vmstat before_reload
/bin/hermit_swap_stats stats before_reload
:> /tmp/dmesg.before.before_reload
capture_dmesg /tmp/dmesg.after.before_reload
emit_new_hermit_dmesg before_reload /tmp/dmesg.before.before_reload /tmp/dmesg.after.before_reload

run_step reset_hermit_stats_reload /bin/hermit_swap_stats reset after_pressure

reload_signal_start=\$(now_ms)
kill -USR1 \$MEMHOG_PID || true
reload_signal_end=\$(now_ms)
log_timing memhog_reload_signal "\$reload_signal_start" "\$reload_signal_end" "pid=\$MEMHOG_PID"

memhog_wait_start=\$(now_ms)
if wait \$MEMHOG_PID; then
    MEMHOG_RC=0
else
    MEMHOG_RC=\$?
fi
memhog_wait_end=\$(now_ms)
log_timing memhog_wait "\$memhog_wait_start" "\$memhog_wait_end" "pid=\$MEMHOG_PID rc=\$MEMHOG_RC"

dump_rswap_dram_stats after_reload
dump_hermit_order_stats after_reload
dump_swap_vmstat after_reload
/bin/hermit_swap_stats stats after_reload
dump_policy_ptebatch after_reload
dump_policy_split after_reload
:> /tmp/dmesg.before.after_reload
capture_dmesg /tmp/dmesg.after.after_reload
emit_new_hermit_dmesg after_reload /tmp/dmesg.before.after_reload /tmp/dmesg.after.after_reload

RSWAP_STORES_AFTER=\$(read_rswap_dram_counter stores)
RSWAP_LOADS_AFTER=\$(read_rswap_dram_counter loads)
RSWAP_ERRORS_AFTER=\$(read_rswap_dram_counter errors)
if [ "$THP_SIZE_KB" -gt 0 ]; then
    LARGE_LOADS_AFTER=\$(read_hermit_order_counter $((THP_SIZE_KB * 1024)) 4)
else
    LARGE_LOADS_AFTER=0
fi
PSWPIN_AFTER=\$(read_vmstat_counter pswpin)
PSWPOUT_AFTER=\$(read_vmstat_counter pswpout)
RAMDISK_WRITE_SECTORS_AFTER=\$(read_ramdisk_write_sectors)
SWAPIN_COST_FAULTS=0
SWAPIN_COST_NS=0
if [ -r /sys/kernel/debug/hermit/swapin_cost_stats ]; then
    SWAPIN_COST_FAULTS=\$(awk '\$1 ~ /^order[0-9]+_faults\$/ { s += \$2 } END { print s + 0 }' \
        /sys/kernel/debug/hermit/swapin_cost_stats)
    SWAPIN_COST_NS=\$(awk '\$1 ~ /^order[0-9]+_ns\$/ { s += \$2 } END { print s + 0 }' \
        /sys/kernel/debug/hermit/swapin_cost_stats)
    SWAPIN_COST_HITS=\$(awk '\$1 == "prefetch_hit_faults" { print \$2 }' \
        /sys/kernel/debug/hermit/swapin_cost_stats)
    echo "SWAPIN_COST: label=after_reload faults=\$SWAPIN_COST_FAULTS total_ns=\$SWAPIN_COST_NS prefetch_hits=\$SWAPIN_COST_HITS"
fi
dump_va_reserve after_reload
echo "VALIDATION_SNAPSHOT: label=after_reload stores=\$RSWAP_STORES_AFTER loads=\$RSWAP_LOADS_AFTER errors=\$RSWAP_ERRORS_AFTER pswpin=\$PSWPIN_AFTER pswpout=\$PSWPOUT_AFTER memhog_rc=\$MEMHOG_RC"

boot_end_ms=\$(now_ms)
log_timing end_to_end_guest "\$boot_start_ms" "\$boot_end_ms" "stores_before=\$RSWAP_STORES_BEFORE loads_before=\$RSWAP_LOADS_BEFORE loads_after=\$RSWAP_LOADS_AFTER errors_after=\$RSWAP_ERRORS_AFTER pswpin_boot=\$PSWPIN_BOOT pswpout_boot=\$PSWPOUT_BOOT pswpin_after=\$PSWPIN_AFTER pswpout_after=\$PSWPOUT_AFTER pswpin_delta=\$((PSWPIN_AFTER - PSWPIN_BOOT)) pswpout_delta=\$((PSWPOUT_AFTER - PSWPOUT_BOOT)) memhog_rc=\$MEMHOG_RC"

VALIDATION_PASS=1
if ! emit_validation_check stores_before_gt_0 "\$RSWAP_STORES_BEFORE" gt 0; then
    VALIDATION_PASS=0
fi
if ! emit_validation_check loads_after_gt_loads_before "\$RSWAP_LOADS_AFTER" gt "\$RSWAP_LOADS_BEFORE"; then
    VALIDATION_PASS=0
fi
if ! emit_validation_check errors_after_eq_0 "\$RSWAP_ERRORS_AFTER" eq 0; then
    VALIDATION_PASS=0
fi
if ! emit_validation_check pswpin_after_gt_boot "\$PSWPIN_AFTER" gt "\$PSWPIN_BOOT"; then
    VALIDATION_PASS=0
fi
if ! emit_validation_check pswpout_after_gt_boot "\$PSWPOUT_AFTER" gt "\$PSWPOUT_BOOT"; then
    VALIDATION_PASS=0
fi
if ! emit_validation_check memhog_rc_eq_0 "\$MEMHOG_RC" eq 0; then
    VALIDATION_PASS=0
fi
if ! emit_validation_check local_swap_write_sectors_unchanged "\$RAMDISK_WRITE_SECTORS_AFTER" eq "\$RAMDISK_WRITE_SECTORS_BOOT"; then
    VALIDATION_PASS=0
fi
if [ -r /sys/kernel/debug/hermit/swapin_cost_stats ]; then
    # The cost table is enabled for this run: the reload must have recorded
    # swap-in faults and non-zero fault time at the folio orders it installed.
    if ! emit_validation_check swapin_cost_faults_gt_0 "\$SWAPIN_COST_FAULTS" gt 0; then
        VALIDATION_PASS=0
    fi
    if ! emit_validation_check swapin_cost_ns_gt_0 "\$SWAPIN_COST_NS" gt 0; then
        VALIDATION_PASS=0
    fi
fi
if [ "$THP_SIZE_KB" -gt 0 ]; then
    if ! emit_validation_check large_stores_before_gt_0 "\${LARGE_STORES_BEFORE:-0}" gt 0; then
        VALIDATION_PASS=0
    fi
    # DRAM always copies base pages, including large-folio tests.
    if ! emit_validation_check large_fallbacks_before_gt_0 "\${LARGE_FALLBACKS_BEFORE:-0}" gt 0; then
        VALIDATION_PASS=0
    fi
fi
if [ "$THP_SIZE_KB" -gt 0 ] && [ "$THP_SIZE_KB" -lt 2048 ] &&
   [ "$BYPASS_SWAPCACHE" = Y ]; then
    if ! emit_validation_check large_loads_after_gt_0 "\${LARGE_LOADS_AFTER:-0}" gt 0; then
        VALIDATION_PASS=0
    fi
fi

if [ "\$VALIDATION_PASS" -eq 1 ]; then
    echo "VALIDATION: PASS"
    poweroff -f
fi

echo "VALIDATION: FAIL"
poweroff -f
EOF
    chmod +x "$INITRAMFS_DIR/init"

    (cd "$INITRAMFS_DIR" && find . -print0 | cpio --null -ov --format=newc | gzip -9 > "$INITRAMFS_IMAGE") >/dev/null
}

run_qemu() {
    local qemu_rc=0

    rm -f "$LOG_FILE" "$SERIAL_LOG"
    timeout --foreground "$TIMEOUT_SEC" \
        "$QEMU_BIN" \
        -machine "accel=$QEMU_ACCEL" \
        -cpu "$QEMU_CPU" \
        -m "$GUEST_RAM_MB" \
        -smp "$SMP" \
        -display none \
        -serial "file:$SERIAL_LOG" \
        -monitor none \
        -no-reboot \
        -kernel "$KERNEL_IMAGE" \
        -initrd "$INITRAMFS_IMAGE" \
        -append "console=ttyS0,115200 earlyprintk=serial,ttyS0,115200 rdinit=/init loglevel=7 noxen nokaslr" > "$LOG_FILE" 2>&1 || qemu_rc=$?

    if [ "$qemu_rc" -ne 0 ] && [ "$qemu_rc" -ne 124 ]; then
        return "$qemu_rc"
    fi
}

extract_summary() {
    if [ -f "$SERIAL_LOG" ]; then
        grep -E '^(TIMING|MEMHOG_STATE|MEMHOG_TIMING|MEMHOG_CHECKSUM|HERMIT_SWAP_STATS|HERMIT_DMESG|HERMIT_ORDER_MASK|HERMIT_ORDER_STATS|RSWAP_DRAM_STATS|THP_STATS|SWAP_VMSTAT|SWAPIN_COST|POLICY_MEDIUM|POLICY_PTEBATCH|POLICY_SPLIT|PEBS_RING|VA_RESERVE|VA_RESERVE_STATS|VALIDATION):' "$SERIAL_LOG" || true
    fi
}

check_numeric_constraints

if [ "$SKIP_BUILD" != "1" ]; then
    "$SCRIPT_DIR/build-qemu-dram.sh"
fi

check_artifacts
build_initramfs
run_qemu
if [ -f "$SERIAL_LOG" ]; then
    cp -f "$SERIAL_LOG" "$WORK_DIR/guest-serial.keep.log"
fi
extract_summary

if [ -f "$SERIAL_LOG" ] && tr -d '\r' < "$SERIAL_LOG" | grep -q '^VALIDATION: PASS$'; then
    echo "QEMU + Hermit DRAM validation succeeded. Serial log: $SERIAL_LOG"
    exit 0
fi

echo "QEMU + Hermit DRAM validation failed. Serial log: $SERIAL_LOG, QEMU log: $LOG_FILE" >&2
exit 1
