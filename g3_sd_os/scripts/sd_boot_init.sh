#!/system/bin/sh
# MIT License — clean-room G3 SD OS stock runtime setup (zram swap + sys_perf cap).
#
# Reproduce the stock start_dji_system.sh / product_config.sh runtime setup
# that the generated SD OS init profile otherwise skips:
#   - 150 MiB lz4 zram swap (priority 100) + swappiness 100. Stock uses ~90 MiB
#     of this swap at idle on the 976 MiB G3; without it an O4 link + DVR
#     background recording exhausts RAM and the UI/media services are killed.
#     The SD kernel normally needs zram0 pre-created (cold-state num_devices=1);
#     if booting an older Image where num_devices was left at 0, create zram0
#     through /sys/class/zram-control/hot_add.
#   - ion stat-show-disable, ftrace off, memory_monitor_enable, and the stock
#     RT scheduler / suspend sysctl settings from product_misc_config and
#     product_debug_*_config.
#   - Deferred initcalls (freq_monitor/iam/ddr_trace/idm/clk_debug/slab_sysfs/
#     pm_sysrq) and free_initmem(), triggered by reading
#     /proc/deferred_initcalls exactly like stock start_dji_system.sh.
#   - Stock sys_perf_monitor 10% CPU cgroup cap (product_debug_late_config).
#
# Staged to /cache/sd_boot_init.sh and started from post-fs-data in sdsvc.x.
set -u

PATH="${G3_BOOT_INIT_PATH:-/system/bin:/system/xbin:/sbin:/usr/bin:/bin}"
export PATH

R="${G3_BOOT_INIT_ROOT:-}"
LOG="${G3_BOOT_INIT_LOG:-$R/data/sd_boot_init.log}"
ZRAM_DEV="${G3_BOOT_INIT_ZRAM_DEV:-$R/dev/block/zram0}"
ZRAM_SYS="$R/sys/block/zram0"
ZRAM_CONTROL="$R/sys/class/zram-control/hot_add"
SWAPS="$R/proc/swaps"
SWAPPINESS="$R/proc/sys/vm/swappiness"
CPUCTL="$R/dev/cpuctl"
TEST_SLEEP="${G3_BOOT_INIT_TEST_SLEEP:-1}"
LIMIT_SYS_PERF="${G3_BOOT_INIT_LIMIT_SYS_PERF:-1}"

mkdir -p "${LOG%/*}" 2>/dev/null || true
log() { printf '%s\n' "$*" >> "$LOG" 2>/dev/null || true; }

try_write() {
    [ -w "$1" ] || return 0
    printf '%s\n' "$2" > "$1" 2>/dev/null || true
}

# Stock platform_fs_config()/start_dji_system.sh scratch directories.
for dir in "$R/data/remote_cache" "$R/data/dji/cfg" "$R/cache/recovery" "$R/blackbox/system/adb" "$R/blackbox/info"; do
    mkdir -p "$dir" 2>/dev/null || true
done

# Stock platform_service_early_config(): increment poweron_count and
# persist.sys.boot_index so dji_blackbox rotates boot/flight indices cleanly.
if [ "${G3_BOOT_INIT_SKIP_BOOT_INDEX:-0}" != 1 ]; then
    poweron_path="$R/blackbox/info/poweron_count"
    poweron=$(cat "$poweron_path" 2>/dev/null || true)
    case "$poweron" in
        ''|*[!0-9]*) poweron=0 ;;
    esac
    printf '%s\n' "$((poweron + 1))" > "$poweron_path" 2>/dev/null || true

    boot_idx_path="$R/blackbox/info/boot_index"
    boot_idx=$(cat "$boot_idx_path" 2>/dev/null || true)
    case "$boot_idx" in
        ''|*[!0-9]*)
            if command -v getprop >/dev/null 2>&1; then
                boot_idx=$(getprop persist.sys.boot_index 2>/dev/null || true)
            fi
            ;;
    esac
    case "$boot_idx" in
        ''|*[!0-9]*) boot_idx=0 ;;
    esac
    next_boot_idx=$((boot_idx + 1))
    printf '%s\n' "$next_boot_idx" > "$boot_idx_path" 2>/dev/null || true
    if command -v setprop >/dev/null 2>&1; then
        setprop persist.sys.boot_index "$next_boot_idx" 2>/dev/null || true
    fi
fi

# Configure 150 MiB lz4 zram swap FIRST (before deferred initcalls) so swap
# headroom is always enabled even if any deferred initcall is slow.
# If an older SD kernel image booted with zram.num_devices=0, create zram0.
if [ ! -d "$ZRAM_SYS" ] && [ -r "$ZRAM_CONTROL" ]; then
    cat "$ZRAM_CONTROL" >/dev/null 2>&1 || true
    for tick in 1 2 3 4 5; do
        [ -d "$ZRAM_SYS" ] && break
        sleep "$TEST_SLEEP"
    done
fi

# Android ueventd normally creates /dev/block/zram0; fall back to mknod from
# the block device major:minor if it has not appeared yet.
if [ -d "$ZRAM_SYS" ] && [ ! -e "$ZRAM_DEV" ] && [ -r "$ZRAM_SYS/dev" ]; then
    majmin=$(cat "$ZRAM_SYS/dev" 2>/dev/null || true)
    case "$majmin" in
        *:*)
            major=${majmin%:*}
            minor=${majmin#*:}
            mkdir -p "${ZRAM_DEV%/*}" 2>/dev/null || true
            if command -v mknod >/dev/null 2>&1; then
                mknod "$ZRAM_DEV" b "$major" "$minor" 2>/dev/null &&
                    chmod 0600 "$ZRAM_DEV" 2>/dev/null || true
            else
                /system/bin/toybox mknod "$ZRAM_DEV" b "$major" "$minor" 2>/dev/null &&
                    chmod 0600 "$ZRAM_DEV" 2>/dev/null || true
            fi
            ;;
    esac
fi

if [ -r "$SWAPS" ] && grep -Fq "$ZRAM_DEV" "$SWAPS" 2>/dev/null; then
    log "zram0 already active in $SWAPS; leaving swap alone"
elif [ ! -d "$ZRAM_SYS" ]; then
    log "zram init failed: $ZRAM_SYS is missing (kernel zram.num_devices=0 and no hot_add)"
else
    # Stock product_misc_config():
    #   echo 1 > /sys/block/zram0/reset
    #   echo lz4 > /sys/block/zram0/comp_algorithm
    #   echo 100 > /proc/sys/vm/swappiness
    #   echo 150M > /sys/block/zram0/disksize
    #   mkswap /dev/block/zram0
    #   swapon -p 100 /dev/block/zram0
    try_write "$ZRAM_SYS/reset" 1
    try_write "$ZRAM_SYS/comp_algorithm" lz4
    try_write "$SWAPPINESS" 100
    if ! printf '150M\n' > "$ZRAM_SYS/disksize" 2>/dev/null; then
        log "zram init failed: cannot write $ZRAM_SYS/disksize"
    elif [ ! -e "$ZRAM_DEV" ]; then
        log "zram init failed: $ZRAM_DEV is missing after disksize"
    else
        if command -v mkswap >/dev/null 2>&1; then
            mkswap "$ZRAM_DEV" >>"$LOG" 2>&1 || log "mkswap $ZRAM_DEV failed"
        else
            /system/bin/toybox mkswap "$ZRAM_DEV" >>"$LOG" 2>&1 || log "toybox mkswap $ZRAM_DEV failed"
        fi
        if command -v swapon >/dev/null 2>&1; then
            swapon -p 100 "$ZRAM_DEV" >>"$LOG" 2>&1 || log "swapon $ZRAM_DEV failed"
        else
            /system/bin/toybox swapon -p 100 "$ZRAM_DEV" >>"$LOG" 2>&1 || log "toybox swapon $ZRAM_DEV failed"
        fi
        if [ -r "$SWAPS" ] && grep -Fq "$ZRAM_DEV" "$SWAPS" 2>/dev/null; then
            log "zram configured: 150M lz4 swap priority 100, swappiness 100"
        else
            log "zram verification failed: $ZRAM_DEV not present in $SWAPS"
        fi
    fi
fi

# Trigger the non-early deferred initcalls and release the 576 KiB .init
# memory, as stock start_dji_system.sh does via platform_module_config().
if [ -r "$R/proc/deferred_initcalls" ]; then
    cat "$R/proc/deferred_initcalls" >/dev/null 2>&1 || true
    log "triggered deferred initcalls"
fi

# Stock product_misc_config(): hide ion debug stats overhead.
try_write "$R/sys/kernel/debug/ion/stat-show-disable" 1

# Stock platform_misc_config()/product_debug_early_config()/debug_late_config().
try_write "$R/proc/sys/kernel/ftrace_enabled" 0
try_write "$R/sys/kernel/debug/tracing/tracing_on" 0
try_write "$R/proc/cpuectlr_debug" 0
try_write "$R/sys/power/pm_debug_messages" 1
try_write "$R/sys/power/pm_freeze_timeout" 5000
try_write "$R/sys/kernel/debug/sched_features" NO_RT_PUSH_IPI
try_write "$R/proc/sys/kernel/sched_rt_pull_count" 0
try_write "$R/proc/sys/kernel/sched_rt_push_count" 10
try_write "$R/proc/sys/kernel/pull_trylock_enable" 1
try_write "$R/sys/kernel/debug/memory_monitor_enable" 1

# Stock product_debug_late_config(): pin fr_processor[0/1] threads to CPU 1.
if command -v taskset >/dev/null 2>&1 && command -v pgrep >/dev/null 2>&1; then
    for proc_pat in 'fr_processor\[0\]' 'fr_processor\[1\]'; do
        for pid in $(pgrep "$proc_pat" 2>/dev/null || true); do
            taskset -ap 2 "$pid" >/dev/null 2>&1 || true
        done
    done
fi

# Stock product_debug_late_config() caps sys_perf_monitor at 10% of one CPU.
# Start this after sys_perf_log; the service is oneshot/asynchronous so the
# bounded wait does not block boot.
if [ "$LIMIT_SYS_PERF" = 1 ] && [ -d "$CPUCTL" ]; then
    mkdir -p "$CPUCTL/sys_perf" 2>/dev/null || true
    try_write "$CPUCTL/sys_perf/cpu.cfs_period_us" 100000
    try_write "$CPUCTL/sys_perf/cpu.cfs_quota_us" 10000
    tick=0
    while [ "$tick" -lt 12 ]; do
        pids=$(pidof sys_perf_monitor 2>/dev/null || pgrep sys_perf_moni 2>/dev/null || true)
        if [ -n "${pids:-}" ]; then
            for pid in $pids; do
                try_write "$CPUCTL/sys_perf/cgroup.procs" "$pid"
            done
            log "sys_perf_monitor capped to 10% CPU (pid $pids)"
            break
        fi
        tick=$((tick + 1))
        [ "$tick" -ge 12 ] || sleep "$TEST_SLEEP"
    done
    [ "$tick" -lt 12 ] || log "sys_perf_monitor pid not found; cgroup cap not applied"
fi
exit 0
