#!/usr/bin/env bash
# Run resident.c, including swapoff, against a disposable virtio swap disk.
set -euo pipefail
image=$(realpath "${1:?usage: test-qemu.sh path/to/bzImage}")
testdir=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
root=$work/guest
mkdir -p "$root"/{bin,dev,proc,sys,tmp}
busybox=$(command -v busybox)
cp "$busybox" "$root/bin/busybox"
# Include the interpreter and shared libraries if BusyBox is dynamically linked.
while read -r lib; do
    mkdir -p "$root$(dirname "$lib")"
    cp -L "$lib" "$root$lib"
done < <(ldd "$busybox" 2>/dev/null | awk '{for (i=1; i<=NF; i++) if ($i ~ /^\//) print $i}')
for name in sh insmod rmmod mount mkdir mkswap swapon cat poweroff; do
    ln -s busybox "$root/bin/$name"
done
"${CC:-cc}" -static -O2 -Wall -Wextra -Werror "$testdir/resident.c" -o "$root/test"
"${CC:-cc}" -static -pthread -O2 -Wall -Wextra -Werror "$testdir/retained.c" -o "$root/retained"
cp "${RSWAP_MODULE:-$testdir/../../../../remoteswap/client/rswap-client.ko}" "$root/rswap-client.ko"
cat > "$root/init" <<'INIT'
#!/bin/sh
export PATH=/bin
/bin/sh -ec '
    mount -t devtmpfs devtmpfs /dev
    mount -t proc proc /proc
    mount -t sysfs sysfs /sys
    mount -t debugfs debugfs /sys/kernel/debug
    mount -t cgroup2 none /sys/fs/cgroup
    echo +memory > /sys/fs/cgroup/cgroup.subtree_control
    mkdir /sys/fs/cgroup/mthp /sys/fs/cgroup/split
    echo $$ > /sys/fs/cgroup/mthp/cgroup.procs
    t=/sys/kernel/mm/transparent_hugepage
    echo never > "$t/enabled"
    for f in "$t"/hugepages-*/enabled; do echo never > "$f"; done
    for s in 16 64; do echo madvise > "$t/hugepages-${s}kB/enabled"; done
    echo 20 > "$t/khugepaged/scan_sleep_millisecs"
    echo 8192 > "$t/khugepaged/pages_to_scan"
    mkswap /dev/vda && swapon /dev/vda
    event=/sys/kernel/tracing/events/hermit_mthp/hermit_mthp_scan
    if mount -t tracefs nodev /sys/kernel/tracing && [ -e "$event/hist" ]; then
        echo "hist:keys=order,result if owner > 0" >> "$event/trigger"
    fi
    /test /dev/vda
    swapon /dev/vda
    insmod /rswap-client.ko rmsize=1
    /retained
    swapon /dev/vda
    echo madvise > "$t/hugepages-32kB/enabled"
    /retained dir12
    cat /sys/kernel/debug/hermit/retain_mthp_stats
    cat /sys/kernel/debug/hermit/va_reserve_stats
    rmmod rswap_client
    echo "backend unregister PASS"
    if [ -e "$event/hist" ]; then
        echo "hist:keys=order,result:pause if owner > 0" >> "$event/trigger"
        cat "$event/hist"
    fi
'
echo "HERMIT_TEST_RC=$?"
cat /sys/kernel/debug/hermit/retain_mthp_stats
cat /sys/kernel/debug/hermit/joint_cold_ro_stats
cat /sys/kernel/debug/hermit/mthp_stats
poweroff -f
INIT
chmod +x "$root/init"
(cd "$root" && find . -print0 | cpio --null -o -H newc --quiet | gzip -1) > "$work/initrd"
truncate -s 96M "$work/swap.img"
timeout 360 qemu-system-x86_64 -accel tcg -cpu max -smp 2 -m 2456 \
    -kernel "$image" -initrd "$work/initrd" -append 'console=ttyS0 panic=-1' \
    -drive "file=$work/swap.img,format=raw,if=virtio" \
    -display none -serial stdio -no-reboot | tee "$work/serial"
grep -q '^backend unregister PASS' "$work/serial"
grep -q '^dir12 swapoff pool_used_pages=0 load_misses=0 errors=0 PASS' "$work/serial"
grep -q '^HERMIT_TEST_RC=0' "$work/serial"
if grep -q '^# event histogram' "$work/serial"; then
    awk '
        /} hitcount:/ {
            key = $3 $5
            if (seen[key]++) exit 1
            if ($5 == "merged") merges[$3] = $NF + 0
        }
        /^    Dropped:/ && $2 != 0 {exit 1}
        /^[24] [0-9]+ [0-9]+/ {actual[$1] = $3 + 0}
        END {
            if (!merges["2,"] || !merges["4,"] ||
                merges["2,"] != actual[2] || merges["4,"] != actual[4]) exit 1
        }' "$work/serial"
fi
if grep -E 'BUG:|WARNING:|possible circular locking|inconsistent lock state|held lock freed|suspicious RCU usage|possible recursive locking|DEBUG_LOCKS_WARN_ON|scheduling while atomic|Kernel panic' "$work/serial"; then
    exit 1
fi
