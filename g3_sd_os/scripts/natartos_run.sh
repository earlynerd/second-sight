#!/system/bin/sh
set -u

fail() { printf '%s\n' "$*" >&2; exit 1; }

cd /vendor/natartos/sd-boot || fail 'The installed SD boot bundle is missing.'
stock_build=$(getprop ro.build.version.incremental)
[ "$stock_build" = '@EXPECTED_BUILD@' ] || fail "Expected stock retail build @EXPECTED_BUILD@, got ${stock_build:-unknown}."
[ "$(uname -r)" = '@EXPECTED_RELEASE@' ] || fail "Expected stock kernel @EXPECTED_RELEASE@, got $(uname -r)."
[ -z "$(getprop ro.boot.init_rc)" ] || fail 'Start the launcher from stock.'
[ "$(cat /sys/kernel/kexec_loaded)" = 0 ] || fail 'The normal kexec slot is busy.'
boot_id=$(cat /proc/sys/kernel/random/boot_id) || fail 'Could not read the stock boot ID.'

# The owner installs this package once. The launcher reads it from vendor.
sha256sum -c payload.sha256 || fail 'The SD boot bundle did not pass verification.'
IFS= read -r bootargs < bootargs || fail 'No kernel boot arguments in the installed bundle.'
IFS= read -r uuid < root_uuid || fail 'No G3ROOT UUID in the installed bundle.'
[ -n "$bootargs" ] && [ -n "$uuid" ] || fail 'Incomplete SD boot bundle.'

scan_sd() {
    part=
    for node in /sys/bus/platform/devices/f9304000.dwsd0/mmc_host/mmc*/mmc*:*/block/mmcblk*/mmcblk*p*; do
        [ -r "$node/partition" ] || continue
        device=/dev/block/${node##*/}
        [ -b "$device" ] || continue
        info=$(timeout -k 1 3 /system/bin/blkid "$device") || continue
        case "$info" in *" UUID=\"$uuid\" "*|*" UUID=\"$uuid\"") ;; *) continue ;; esac
        case "$info" in *' TYPE="ext4" '*|*' TYPE="ext4"') ;; *) continue ;; esac
        [ -z "$part" ] || fail 'Multiple SD partitions match this bundle.'
        part=$device
    done
    [ -n "$part" ] || fail 'The removable G3ROOT partition does not match this bundle.'
    printf 'verified_sd=%s\n' "$part"
}

scan_sd
loaded=0
natartos_parent=
natartos_owner=
gui_request=
stock_video=
stock_video_id=
stock_video_mount=

unmount_stock_video() {
    report=$(/system/bin/sh ./stock_transition.sh report) || fail 'Stock preflight failed.'
    if printf '%s\n' "$report" | grep -Fxq 'sd_mounts=none'; then
        printf '%s\n' "$report"
        return
    fi

    mount_line=$(printf '%s\n' "$report" | grep -m 1 -E \
        '^[0-9]+ [0-9]+ [0-9]+:[0-9]+ / /mnt/media_rw/sdcard0 .* - exfat /dev/block/vold/sdcard0 ') ||
        fail 'The SD card has a mount the launcher cannot eject.'
    device_number=$(printf '%s\n' "$mount_line" | cut -d ' ' -f 3)
    volume=$(readlink -f "/sys/dev/block/$device_number") || fail 'Could not identify the stock SD volume.'
    disk=${part##*/}
    disk=${disk%p*}
    case "${volume##*/}" in
        "$disk"p[0-9]*) ;;
        *) fail 'Stock sdcard0 is not on the verified boot card.' ;;
    esac
    candidate=/dev/block/${volume##*/}
    info=$(timeout -k 1 3 /system/bin/blkid "$candidate") || fail 'Could not identify the stock SD filesystem.'
    case "$info" in
        *'LABEL="G3VIDEO"'*'TYPE="exfat"'*) ;;
        *) fail 'Stock sdcard0 does not contain the G3VIDEO filesystem.' ;;
    esac

    stock_video=$candidate
    stock_video_id=$info
    stock_video_mount=" $device_number / /mnt/media_rw/sdcard0 "
    timeout -k 1 6 /system/bin/test_hal_storage -c '0 volume unmount sdcard0' ||
        fail 'Stock could not eject G3VIDEO. Finish recording or file transfers and try again.'
    for tick in 1 2 3 4 5; do
        report=$(/system/bin/sh ./stock_transition.sh report) || fail 'Could not verify the SD unmount.'
        if printf '%s\n' "$report" | grep -Fxq 'sd_mounts=none'; then
            printf 'stock_sdcard0=unmounted\n%s\n' "$report"
            return
        fi
        sleep 1
    done
    printf '%s\n' "$report"
    fail 'The SD card is still mounted. Finish recording or file transfers and try again.'
}

restore_stock_video() {
    grep -Fq "$stock_video_mount" /proc/1/mountinfo && return 0
    [ "$(timeout -k 1 3 /system/bin/blkid "$stock_video")" = "$stock_video_id" ] || return 1
    timeout -k 1 6 /system/bin/test_hal_storage -c '0 volume mount sdcard0' || return 1
    for tick in 1 2 3 4 5; do
        grep -Fq "$stock_video_mount" /proc/1/mountinfo && return 0
        sleep 1
    done
    return 1
}

supervisor_kind() {
    case "$(readlink "/proc/$1/exe")" in
        /vendor/lib64/natartos_boot/boot-supervisor) printf 'boot-supervisor\n' ;;
        /system/bin/sh)
            [ "$(tr '\000' '\n' < "/proc/$1/cmdline" | sed -n '2p')" = /vendor/natartos/inject.sh ] || return 1
            printf 'inject.sh\n'
            ;;
        *) return 1 ;;
    esac
}

gui_parent() {
    sed -n 's/^PPid:[[:space:]]*//p' "/proc/$1/status"
}

live_gui() {
    # The paused supervisor cannot reap its old GUI until it is resumed.
    for pid in $(pidof dji_glasses); do
        if [ "$(readlink "/proc/$pid/exe" 2>/dev/null)" = /system/bin/dji_glasses ]; then
            printf '%s\n' "$pid"
        fi
    done
}

use_init_display() {
    [ "$(getprop init.svc.dji_glasses)" = stopped ] || return 0
    gui=$(live_gui)
    [ "$(readlink "/proc/$gui/exe")" = /system/bin/dji_glasses ] || fail 'Expected a single stock GUI executable.'
    parent=$(gui_parent "$gui") || fail 'Could not identify the Natartos injector.'
    natartos_owner=$(supervisor_kind "$parent") || fail 'Could not verify the active Natartos supervisor.'
    gui_request=$(getprop dji.glasses_service)
    case "$gui_request" in 0|1) ;; *) fail 'Unexpected stock GUI service request.' ;; esac
    [ ! -e /data/local/tmp/fb_override ] || fail 'Exit the current Natartos display app first.'

    natartos_parent=$parent
    kill -STOP "$natartos_parent" || fail 'Could not pause the Natartos respawner.'
    [ "$(gui_parent "$gui")" = "$natartos_parent" ] || fail 'The GUI changed during preparation.'
    if [ "$natartos_owner" = inject.sh ]; then
        touch /data/local/tmp/natartos_restart || fail 'Could not mark the intentional Natartos GUI restart.'
    fi
    kill -TERM "$gui" || fail 'Could not stop the Natartos GUI.'
    for tick in 1 2 3 4 5 6 7 8; do
        if [ -z "$(live_gui)" ]; then
            if [ "$gui_request" = 0 ]; then
                setprop dji.glasses_service 1 || fail 'Could not request native display startup.'
            else
                /system/bin/start dji_glasses || fail 'Could not request the native stock GUI.'
            fi
            for started in 1 2 3 4 5 6 7 8; do
                if [ "$(getprop init.svc.dji_glasses)" = running ] &&
                    [ "$(grep -c 'out port: .*[(]on:1[)]' /proc/display/status)" = 2 ]; then
                    printf 'display_handoff=stock_init\n'
                    return
                fi
                sleep 1
            done
            fail 'The native stock GUI did not become ready.'
        fi
        sleep 1
    done
    fail 'The Natartos GUI did not exit.'
}

restore_natartos() {
    [ "$(supervisor_kind "$natartos_parent")" = "$natartos_owner" ] || return 1
    if [ "$(getprop dji.glasses_service)" != "$gui_request" ]; then
        setprop dji.glasses_service "$gui_request" || return 1
    fi
    if [ "$(getprop init.svc.dji_glasses)" != stopped ]; then
        /system/bin/stop dji_glasses || return 1
    fi
    for tick in 1 2 3 4 5 6 7 8; do
        [ "$(getprop init.svc.dji_glasses)" = stopped ] && break
        sleep 1
    done
    [ "$(getprop init.svc.dji_glasses)" = stopped ] || return 1
    kill -CONT "$natartos_parent" || return 1
    for tick in 1 2 3 4 5 6 7 8; do
        gui=$(live_gui)
        [ -n "$gui" ] && [ "$(gui_parent "$gui")" = "$natartos_parent" ] &&
            grep -Fq '/vendor/natartos/natartos_loader.so' "/proc/$gui/maps" &&
            [ "$(grep -c 'out port: .*[(]on:1[)]' /proc/display/status)" = 2 ] && return 0
        sleep 1
    done
    return 1
}

restore_stock_session() {
    result=$?
    trap - EXIT
    [ "$(cat /proc/sys/kernel/random/boot_id)" = "$boot_id" ] || exit "$result"
    if [ "$loaded" = 1 ]; then
        if /system/bin/kexec -u && [ "$(cat /sys/kernel/kexec_loaded)" = 0 ]; then
            printf 'normal_kexec_slot=cleared\n'
        else
            printf 'Could not verify unloading the normal kexec slot.\n' >&2
            result=1
        fi
    fi
    if [ -n "$natartos_parent" ]; then
        if restore_natartos; then
            printf 'natartos_gui=restored\n'
        else
            printf 'Could not verify Natartos GUI restoration.\n' >&2
            result=1
        fi
    fi
    if [ -n "$stock_video" ]; then
        if restore_stock_video; then
            printf 'stock_sdcard0=restored\n'
        else
            printf 'Could not verify remounting G3VIDEO in stock.\n' >&2
            result=1
        fi
    fi
    exit "$result"
}
trap restore_stock_session EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

unmount_stock_video
[ "$(cat /sys/kernel/kexec_loaded)" = 0 ] || fail 'The normal kexec slot is busy.'
/system/bin/kexec -l ./Image --dtb=./retail-ram.dtb --initrd=./rootfs.cpio.gz \
    "--append=$bootargs" --mem-min=0x5000000 --mem-max=0x1dffffff || fail 'Stock kexec could not load the verified bundle.'
loaded=1
[ "$(cat /sys/kernel/kexec_loaded)" = 1 ] || fail 'The normal kexec slot did not confirm the load.'
scan_sd
use_init_display
/system/bin/sh ./stock_transition.sh -- /system/bin/kexec -e || fail 'Cleanup or SD handoff failed. See stock restoration above.'
fail 'kexec returned on stock. See service restoration above.'
