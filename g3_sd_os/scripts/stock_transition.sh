#!/system/bin/sh

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

usage() {
    fail 'Usage: sh stock_transition.sh [report | -- COMMAND [ARGS...]]'
}

mode=cleanup
case "${1-}:$#" in
    :0) ;;
    report:1) mode=report ;;
    --:*) [ "$#" -ge 2 ] || usage; shift ;;
    *) usage ;;
esac

[ "$(id -u)" = 0 ] || fail 'Run from the existing root ADB session.'
stock_build=$(getprop ro.build.version.incremental)
[ "$stock_build" = '@EXPECTED_BUILD@' ] || fail "Expected retail build @EXPECTED_BUILD@, got ${stock_build:-unknown}."
expected_mic_sha256=@EXPECTED_MIC_SHA256@

# The external card's mmcblk number can change. Match devices by the SD
# controller and mounts by major:minor, including mounts made via aliases.
sd_host=/sys/bus/platform/devices/f9304000.dwsd0/mmc_host
[ -d "$sd_host" ] || fail 'The stock SD host is missing.'

check_sd_mounts() {
    devices=
    for disk in "$sd_host"/mmc*/mmc*:*/block/mmcblk*; do
        [ -d "$disk" ] || continue
        printf 'sd_disk=%s\n' "${disk##*/}"
        for devfile in "$disk/dev" "$disk"/mmcblk*p*/dev; do
            [ -f "$devfile" ] || continue
            IFS= read -r device < "$devfile" || fail "Cannot read $devfile"
            case "$device" in
                ''|*[!0-9:]*) fail "Unexpected device number in $devfile" ;;
            esac
            devices="${devices}${devices:+|}$device"
        done
    done

    sd_mounts=none
    for namespace in 1 self; do
        mountinfo=/proc/$namespace/mountinfo
        [ -r "$mountinfo" ] || fail "Cannot inspect $mountinfo"
        [ -n "$devices" ] || continue
        if mounts=$(grep -E "^[0-9]+ [0-9]+ ($devices) " "$mountinfo"); then
            printf 'sd_mountinfo=%s\n%s\n' "$mountinfo" "$mounts"
            sd_mounts=present
        elif [ "$?" -ne 1 ]; then
            fail "Cannot read $mountinfo"
        fi
    done
    printf 'sd_mounts=%s\n' "$sd_mounts"
}

report_state() {
    for path in /proc/sys/kernel/random/boot_id /proc/uptime \
        /sys/kernel/kexec_loaded /sys/kernel/kexec_crash_loaded \
        /sys/devices/system/clocksource/clocksource0/current_clocksource \
        /sys/devices/system/clockevents/clockevent*/current_device; do
        [ -f "$path" ] || continue
        printf '%s=' "$path"
        cat "$path" || fail "Cannot read $path"
    done
    grep -E 'arch_timer|timer0_|GICv3[[:space:]]+54[[:space:]]|dw_axi_dmac_chan[23]|xhci-hcd|dwc3|mmc[0-9]|scmi_ipcm|dsi_irq|vop[01]_bld|[[:space:]]mipi$' \
        /proc/interrupts || fail 'Stock interrupt counters unavailable.'
}

read_power_state() {
    if value=$(cat "$1" 2>/dev/null) && [ -n "$value" ]; then
        printf '%s' "$value"
    else
        printf 'unavailable'
    fi
}

camera_devices='f3820000.vtx f3800000.mctf2 f3000000.e3t-camera f31c0000.combo_phy'
camera_domains=/sys/kernel/debug/pm_genpd
camera_noc=f38f0000.mctf_noc
camera_noc_power=/sys/bus/platform/devices/$camera_noc/power

report_camera_power() {
    for name in $camera_devices; do
        path=/sys/bus/platform/devices/$name
        if [ ! -d "$path" ]; then
            printf 'camera_device=%s unavailable\n' "$name"
            continue
        fi
        driver=$(readlink "$path/driver" 2>/dev/null) || driver=unbound
        printf 'camera_device=%s driver=%s control=%s runtime=%s\n' \
            "$name" "${driver##*/}" "$(read_power_state "$path/power/control")" \
            "$(read_power_state "$path/power/runtime_status")"
        printf 'camera_runtime_usage=%s count=%s\n' \
            "$name" "$(read_power_state "$path/power/runtime_usage")"
    done

    printf 'camera_interconnect=%s control=%s runtime=%s usage=%s\n' "$camera_noc" \
        "$(read_power_state "$camera_noc_power/control")" \
        "$(read_power_state "$camera_noc_power/runtime_status")" \
        "$(read_power_state "$camera_noc_power/runtime_usage")"
    for domain in VISUB_MCTFSUB_OTHER MCTF VISUB; do
        printf 'camera_domain=%s state=%s\n' "$domain" \
            "$(read_power_state "$camera_domains/$domain/current_state")"
    done
}

report_dma() {
    printf 'wireless_mic_service=%s\n' "$(getprop init.svc.dji_gfsk_agent)"
    printf 'sdr_agent_service=%s dmac1_runtime=%s\n' \
        "$(getprop init.svc.dji_sdrs_agent)" "$(read_power_state "$sdr_dma_power")"
    for channel in /sys/class/dma/dma*; do
        [ -d "$channel" ] || continue
        references=$(read_power_state "$channel/in_use")
        [ "$references" = 0 ] && continue
        printf 'dma_channel=%s in_use=%s\n' "${channel##*/}" "$references"
    done
}

camera_interconnect_is_held() {
    [ "$(read_power_state "$camera_noc_power/control")" = on ] &&
        [ "$(read_power_state "$camera_noc_power/runtime_status")" = active ] &&
        [ "$(read_power_state "$camera_noc_power/runtime_usage")" = 1 ] &&
        [ "$(read_power_state "$camera_domains/VISUB/current_state")" = on ] &&
        [ "$(read_power_state "$camera_domains/VISUB_MCTFSUB_OTHER/current_state")" = on ]
}

camera_is_idle() {
    [ "$(getprop dji.camera_service)" = 0 ] &&
        [ "$(getprop init.svc.dji_camera3)" = stopped ] || return 1
    for name in $camera_devices; do
        path=/sys/bus/platform/devices/$name/power
        [ "$(read_power_state "$path/runtime_status")" = suspended ] &&
            [ "$(read_power_state "$path/runtime_usage")" = 0 ] || return 1
    done
    [ "$(read_power_state "$camera_domains/MCTF/current_state")" = off-0 ] &&
        camera_interconnect_is_held
}

dma_has_mask() {
    [ "$(read_power_state "$1")" = active ] || return 1
    channel_enable=$(/system/xbin/busybox devmem "$2" 32) || return 1
    case "$channel_enable" in
        0x*) ;;
        *) return 1 ;;
    esac
    case "${channel_enable#0x}" in
        ''|*[!0-9a-fA-F]*) return 1 ;;
    esac
    [ "$((channel_enable & $3))" = "$4" ]
}

mic_dma_has_mask() {
    # DMA0 CH_EN bits 2 and 3 are the verified wireless microphone pair.
    dma_has_mask /sys/bus/platform/devices/f8110000.dmac0/power/runtime_status 0xf8110018 12 "$1"
}

mic_is_idle() {
    [ "$(getprop dji.gfsk_agent_service)" = 0 ] &&
        [ "$(getprop init.svc.dji_gfsk_agent)" = stopped ] &&
        mic_dma_has_mask 0
}

sdr_dma_power=/sys/bus/platform/devices/f8111000.dmac1/power/runtime_status

sdr_uart_is_running() {
    [ "$(getprop dji.sdrs_agent_service)" = 1 ] &&
        [ "$(getprop init.svc.dji_sdrs_agent)" = running ] &&
        [ "$(read_power_state /sys/class/dma/dma1chan2/in_use)" = 1 ] &&
        [ "$(read_power_state /sys/class/dma/dma1chan3/in_use)" = 1 ] &&
        dma_has_mask "$sdr_dma_power" 0xf8111018 4 4
}

sdr_uart_is_idle() {
    # The 8250 last close terminates and releases both DMA channels. In
    # the qualified stock configuration this also runtime-suspends DMA1.
    # Do not read the MMIO register with the controller clock gated.
    [ "$(getprop dji.sdrs_agent_service)" = 0 ] &&
        [ "$(getprop init.svc.dji_sdrs_agent)" = stopped ] &&
        [ "$(read_power_state /sys/class/dma/dma1chan2/in_use)" = 0 ] &&
        [ "$(read_power_state /sys/class/dma/dma1chan3/in_use)" = 0 ] &&
        [ "$(read_power_state "$sdr_dma_power")" = suspended ]
}

display_power=/sys/bus/platform/devices/f3480000.lcdc/power
display_devices='dji_arhome:dji.arhome_service dji_media_server:dji.media_server dji_glasses:dji.glasses_service'

report_display() {
    printf 'display_runtime=%s usage=%s\n' "$(read_power_state "$display_power/runtime_status")" \
        "$(read_power_state "$display_power/runtime_usage")"
    grep -E '^(VOP |[[:space:]]+(NOT IN USED!|out port:))' /proc/display/status 2>/dev/null || :
}

display_services_are() {
    for client in $display_devices; do
        [ "$(getprop "${client#*:}")" = "$1" ] &&
            [ "$(getprop "init.svc.${client%:*}")" = "$2" ] || return 1
    done
}

display_is_running() {
    display_services_are 1 running &&
        [ "$(read_power_state "$display_power/runtime_status")" = active ] &&
        [ "$(grep -c 'out port: .*[(]on:1[)]' /proc/display/status)" = 2 ]
}

display_is_idle() {
    display_services_are 0 stopped &&
        [ "$(grep -Ec '^[[:space:]]+NOT IN USED!$' /proc/display/status)" = 2 ] &&
        [ "$(read_power_state "$display_power/runtime_status")" = suspended ] &&
        [ "$(read_power_state "$display_power/runtime_usage")" = 0 ] &&
        [ "$(grep -Ec '^[[:space:]]+(vo_noc_lcdc_(main|sub)_axi_clk|lcdc_(main|sub)_pixelclk)[[:space:]]+0[[:space:]]+0[[:space:]]' \
            /sys/kernel/debug/clk/clk_summary)" = 4 ]
}

ddr_trace_dev=/sys/devices/platform/soc/f8100000.apb/f5f0f000.ddr_trace
ddr_trace_status=$ddr_trace_dev/status

report_ddr_trace() {
    printf 'sys_perf_service=%s ddr_trace_status=%s\n' \
        "$(getprop init.svc.sys_perf_log)" "$(read_power_state "$ddr_trace_status")"
}

ddr_trace_hw_is_idle() {
    # DDR trace control register bit 2 reflects active hardware DMA tracing.
    ddr_trace_ctrl=$(/system/xbin/busybox devmem 0xf5f0f000 32) || return 1
    case "$ddr_trace_ctrl" in
        0x*) ;;
        *) return 1 ;;
    esac
    case "${ddr_trace_ctrl#0x}" in
        ''|*[!0-9a-fA-F]*) return 1 ;;
    esac
    [ "$((ddr_trace_ctrl & 4))" = 0 ]
}

ddr_trace_is_idle() {
    case "$(getprop init.svc.sys_perf_log)" in
        ''|stopped) ;;
        *) return 1 ;;
    esac
    ! pidof sys_perf_monitor >/dev/null &&
        [ "$(read_power_state "$ddr_trace_status")" = DISABLE ] &&
        ddr_trace_hw_is_idle
}

restore_services() {
    status=$?
    trap - EXIT
    [ "$(cat /proc/sys/kernel/random/boot_id)" = "$cleanup_boot" ] || exit "$status"
    if [ "$restore_sdr_uart" = 1 ]; then
        setprop dji.sdrs_agent_service 1 || status=1
    fi
    if [ "$restore_mic" = 1 ]; then
        setprop dji.gfsk_agent_service 1 || status=1
    fi
    if [ "$restore_camera" = 1 ]; then
        setprop dji.camera_service 1 || status=1
    fi
    if [ "$restore_display" = 1 ]; then
        setprop dji.glasses_service 1 || status=1
        setprop dji.media_server 1 || status=1
        setprop dji.arhome_service 1 || status=1
    fi
    if [ "$restore_sys_perf" = 1 ]; then
        setprop ctl.start sys_perf_log || status=1
    elif [ "$restore_ddr_trace" = 1 ]; then
        printf '1\n' > "$ddr_trace_status" || status=1
    fi

    for tick in 1 2 3 4 5 6 7 8; do
        if [ "$restore_camera" = 1 ] && [ "$(getprop init.svc.dji_camera3)" = running ] &&
            [ "$(read_power_state /sys/bus/platform/devices/f3000000.e3t-camera/power/runtime_status)" = active ]; then
            printf 'camera_service=restored\n'
            restore_camera=0
        fi
        if [ "$restore_camera" = 0 ] && [ "$restore_camera_noc" = 1 ]; then
            release_camera_interconnect || status=1
        fi
        if [ "$restore_mic" = 1 ] && [ "$(getprop init.svc.dji_gfsk_agent)" = running ] &&
            mic_dma_has_mask 12; then
            printf 'wireless_mic_service=restored\n'
            restore_mic=0
        fi
        if [ "$restore_sdr_uart" = 1 ] && sdr_uart_is_running; then
            printf 'sdr_uart_service=restored\n'
            restore_sdr_uart=0
        fi
        if [ "$restore_display" = 1 ] && display_is_running; then
            printf 'display_services=restored\n'
            restore_display=0
        fi
        if [ "$restore_sys_perf" = 1 ] && [ "$(getprop init.svc.sys_perf_log)" = running ] &&
            [ "$(read_power_state "$ddr_trace_status")" = ENABLE ]; then
            printf 'sys_perf_service=restored\n'
            restore_sys_perf=0
        fi
        if [ "$restore_ddr_trace" = 1 ] && [ "$(read_power_state "$ddr_trace_status")" = ENABLE ]; then
            printf 'ddr_trace=restored\n'
            restore_ddr_trace=0
        fi
        [ "$restore_camera" = 0 ] && [ "$restore_camera_noc" = 0 ] && [ "$restore_mic" = 0 ] &&
            [ "$restore_sdr_uart" = 0 ] && [ "$restore_display" = 0 ] &&
            [ "$restore_sys_perf" = 0 ] && [ "$restore_ddr_trace" = 0 ] && exit "$status"
        sleep 1
    done
    # Return the interconnect to its original policy even if the camera failed to restart.
    [ "$restore_camera_noc" = 0 ] || release_camera_interconnect || status=1
    printf 'Stock service restoration did not verify. Pending camera=%s camera_interconnect=%s wireless_mic=%s sdr_uart=%s display=%s sys_perf=%s ddr_trace=%s\n' \
        "$restore_camera" "$restore_camera_noc" "$restore_mic" "$restore_sdr_uart" "$restore_display" "$restore_sys_perf" "$restore_ddr_trace" >&2
    [ "$status" -ne 0 ] || status=1
    exit "$status"
}

has_init_actions() {
    rc=$1
    property=$2
    service=$3
    tr -d '\r' < "$rc" | grep -A1 -Fx "on property:$property=0" |
        grep -Eq "^[[:space:]]+stop[[:space:]]+$service$" &&
    tr -d '\r' < "$rc" | grep -A1 -Fx "on property:$property=1" |
        grep -Eq "^[[:space:]]+start[[:space:]]+$service$"
}

release_camera_interconnect() {
    printf 'auto\n' > "$camera_noc_power/control" &&
        [ "$(read_power_state "$camera_noc_power/control")" = auto ] &&
        [ "$(read_power_state "$camera_noc_power/runtime_usage")" = 0 ] || return 1
    restore_camera_noc=0
    printf 'camera_interconnect=restored\n'
}

prepare_camera() {
    camera_is_idle && return 0
    [ "$(getprop dji.camera_service)" = 1 ] &&
        [ "$(getprop init.svc.dji_camera3)" = running ] ||
        fail 'Expected the stock camera service to be running.'
    has_init_actions /system/etc/init/dji_camera3.rc dji.camera_service dji_camera3 ||
        fail 'Could not confirm the stock camera lifecycle actions.'
    [ "$(read_power_state "$camera_domains/VISUB/current_state")" = on ] &&
        grep -Fxq "/devices/platform/soc/$camera_noc" "$camera_domains/VISUB_MCTFSUB_OTHER/devices" ||
        fail 'Expected VISUB to be powered with its stock interconnect monitor.'
    if ! camera_interconnect_is_held; then
        [ "$(read_power_state "$camera_noc_power/control")" = auto ] &&
            [ "$(read_power_state "$camera_noc_power/runtime_usage")" = 0 ] ||
            fail 'Unexpected camera interconnect runtime policy.'
        restore_camera_noc=1
        printf 'on\n' > "$camera_noc_power/control" || fail 'Could not hold VISUB during camera shutdown.'
        camera_interconnect_is_held || fail 'VISUB interconnect hold did not take effect.'
    fi
    restore_camera=1
    setprop dji.camera_service 0 || fail 'Could not stop the stock camera service.'
    for tick in 1 2 3 4 5 6 7 8; do
        camera_is_idle && return 0
        sleep 1
    done
    report_camera_power
    fail 'The camera did not drain with VISUB held.'
}

prepare_mic() {
    mic_is_idle && return 0
    mic_module=$(sha256sum /system/lib/modules/spi-slave-nrf52810-rx.ko) ||
        fail 'The stock wireless microphone driver is unavailable.'
    [ "${mic_module%% *}" = "$expected_mic_sha256" ] ||
        fail 'The stock wireless microphone driver does not match the verified build.'
    has_init_actions /init.rc dji.gfsk_agent_service dji_gfsk_agent ||
        fail 'Could not confirm the stock wireless microphone lifecycle actions.'
    [ "$(getprop dji.gfsk_agent_service)" = 1 ] &&
        [ "$(getprop init.svc.dji_gfsk_agent)" = running ] &&
        mic_dma_has_mask 12 ||
        fail 'Expected the stock wireless microphone service and both DMA channels to be active.'
    [ "$(read_power_state /proc/asound/card0/pcm0c/sub0/status)" = closed ] &&
        [ "$(read_power_state /proc/asound/card0/pcm0p/sub0/status)" = closed ] ||
        fail 'Finish stock audio capture or playback before stopping the microphone.'

    restore_mic=1
    setprop dji.gfsk_agent_service 0 || fail 'Could not stop the wireless microphone service.'
    for tick in 1 2 3 4 5 6 7 8; do
        if [ "$(getprop init.svc.dji_gfsk_agent)" = stopped ] && ! pidof dji_gfsk_agent >/dev/null; then
            "$mic_stop" || fail 'The wireless microphone driver did not accept the stop.'
            mic_is_idle || fail 'Wireless microphone DMA channels are still enabled.'
            return 0
        fi
        sleep 1
    done
    fail 'The wireless microphone service is still running.'
}

prepare_sdr_uart() {
    sdr_uart_is_idle && return 0
    has_init_actions /init.rc dji.sdrs_agent_service dji_sdrs_agent ||
        fail 'Could not confirm the stock SDR agent lifecycle actions.'
    # Camera/mic teardown can briefly race the SDR UART state; wait a short
    # bounded window instead of aborting the handoff on the first sample.
    for tick in 1 2 3 4 5 6 7 8; do
        sdr_uart_is_idle && return 0
        sdr_uart_is_running && break
        [ "$tick" = 8 ] && break
        sleep 1
    done
    sdr_uart_is_running || fail 'Expected an active stock SDR UART DMA receiver.'

    restore_sdr_uart=1
    setprop dji.sdrs_agent_service 0 || fail 'Could not stop the stock SDR agent.'
    for tick in 1 2 3 4 5 6 7 8; do
        sdr_uart_is_idle && return 0
        sleep 1
    done
    report_dma
    fail 'The stock SDR UART did not release both DMA channels and suspend DMA1.'
}

prepare_display() {
    display_is_idle && return 0
    for client in $display_devices; do
        has_init_actions "/system/etc/init/${client%:*}.rc" "${client#*:}" "${client%:*}" ||
            fail "Could not confirm the stock lifecycle actions for ${client%:*}."
    done
    display_is_running || fail 'Expected both stock display outputs to be active.'

    restore_display=1
    for client in $display_devices; do
        setprop "${client#*:}" 0 || fail "Could not stop ${client%:*}."
    done
    for tick in 1 2 3 4 5 6 7 8; do
        display_is_idle && return 0
        sleep 1
    done
    report_display
    fail 'The stock VOPs or LCDC clocks did not become idle.'
}

prepare_ddr_trace() {
    [ -f "$ddr_trace_status" ] || fail 'The stock DDR trace device is unavailable.'
    ddr_trace_is_idle && return 0
    case "$(getprop init.svc.sys_perf_log)" in
        ''|stopped) ;;
        *)
            restore_sys_perf=1
            setprop ctl.stop sys_perf_log || fail 'Could not stop the stock system performance monitor.'
            sys_perf_stopped=0
            for tick in 1 2 3 4 5 6 7 8; do
                if [ "$(getprop init.svc.sys_perf_log)" = stopped ] && ! pidof sys_perf_monitor >/dev/null; then
                    sys_perf_stopped=1
                    break
                fi
                sleep 1
            done
            [ "$sys_perf_stopped" = 1 ] || fail 'The stock system performance monitor is still running.'
            ;;
    esac
    if [ "$(read_power_state "$ddr_trace_status")" != DISABLE ] || ! ddr_trace_hw_is_idle; then
        [ "$restore_sys_perf" = 1 ] || restore_ddr_trace=1
        printf '0\n' > "$ddr_trace_status" || fail 'Could not disable the stock DDR trace DMA engine.'
        for tick in 1 2 3 4; do
            ddr_trace_is_idle && return 0
            sleep 1
        done
    fi
    ddr_trace_is_idle && return 0
    report_ddr_trace
    fail 'The stock DDR trace DMA engine did not stop.'
}

check_sd_mounts
report_state
if [ "$mode" = report ]; then
    report_camera_power
    report_dma
    report_display
    report_ddr_trace
    exit 0
fi
[ "$sd_mounts" = none ] || fail 'Finish stock card activity and unmount the SD card before preparing the handoff.'
[ -z "$(getprop ro.boot.init_rc)" ] ||
    fail 'Hardware cleanup is for the outgoing stock boot.'
mic_stop=$(dirname "$0")/stop_stock_mic_dma
[ -f "$mic_stop" ] && [ -x "$mic_stop" ] && [ ! -L "$mic_stop" ] ||
    fail 'Stage the executable stop_stock_mic_dma alongside stock_transition.sh.'
cleanup_boot=$(cat /proc/sys/kernel/random/boot_id) ||
    fail 'Could not identify the outgoing stock boot.'
restore_camera=0
restore_camera_noc=0
restore_mic=0
restore_sdr_uart=0
restore_display=0
restore_sys_perf=0
restore_ddr_trace=0
trap restore_services EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
prepare_camera
prepare_mic
prepare_sdr_uart
prepare_display
prepare_ddr_trace

timeout -k 2 12 sync || fail 'Stock sync failed or timed out.'
printf 'sync=complete\n'
check_sd_mounts
[ "$sd_mounts" = none ] || fail 'The SD card mounted during the flush.'
report_camera_power
report_dma
report_display
report_ddr_trace
printf 'storage_preflight=complete\n'
[ "$(cat /proc/sys/kernel/random/boot_id)" = "$cleanup_boot" ] ||
    fail 'Stock rebooted during storage preparation.'
camera_is_idle || fail 'Camera activity resumed during storage preparation.'
printf 'camera_preflight=quiescent\n'
mic_is_idle || fail 'Wireless microphone activity resumed during storage preparation.'
printf 'wireless_mic_preflight=quiescent\n'
sdr_uart_is_idle || fail 'SDR UART activity resumed during storage preparation.'
printf 'sdr_uart_preflight=quiescent\n'
display_is_idle || fail 'Display activity resumed during storage preparation.'
printf 'display_preflight=quiescent\n'
ddr_trace_is_idle || fail 'DDR trace activity resumed during storage preparation.'
printf 'ddr_trace_preflight=quiescent\n'
printf 'cleanup=complete\n'
if [ "$#" -eq 0 ]; then
    trap - EXIT
    exit 0
fi
"$@"
