#!/system/bin/sh
# Standalone card-present SD OS kexec handoff script (installed at /vendor/g3_sd_boot/autoboot.sh).
# Runs on the profile-selected stock build after autoboot verifies card presence, Back-cancel grace window,
# and session SELinux permissive.
set -u

fail() { printf '%s\n' "$*" >&2; exit 1; }

cd /data/g3_sd_boot || fail 'The installed SD auto-boot payload is missing.'
stock_build=$(getprop ro.build.version.incremental)
[ "$stock_build" = '@EXPECTED_BUILD@' ] || fail "Expected stock retail build @EXPECTED_BUILD@, got ${stock_build:-unknown}."
[ "$(uname -r)" = '@EXPECTED_RELEASE@' ] || fail "Expected stock kernel @EXPECTED_RELEASE@, got $(uname -r)."
[ -z "$(getprop ro.boot.init_rc)" ] || fail 'Auto-boot runs only from stock.'
[ "$(cat /sys/kernel/kexec_loaded)" = 0 ] || fail 'The normal kexec slot is busy.'
boot_id=$(cat /proc/sys/kernel/random/boot_id) || fail 'Could not read the stock boot ID.'

sha256sum -c /vendor/g3_sd_boot/payload.sha256 || fail 'The SD boot bundle did not pass verification.'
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
stock_video=
stock_video_id=
stock_video_mount=

unmount_stock_video() {
    report=$(/system/bin/sh /vendor/g3_sd_boot/stock_transition.sh report) || fail 'Stock preflight failed.'
    if printf '%s\n' "$report" | grep -Fxq 'sd_mounts=none'; then
        printf '%s\n' "$report"
        return
    fi

    mount_line=$(printf '%s\n' "$report" | grep -m 1 -E \
        '^[0-9]+ [0-9]+ [0-9]+:[0-9]+ / /mnt/media_rw/sdcard0 .* - exfat /dev/block/vold/sdcard0 ') ||
        fail 'The SD card has a mount auto-boot cannot eject.'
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
        fail 'Stock could not eject G3VIDEO.'
    for tick in 1 2 3 4 5; do
        report=$(/system/bin/sh /vendor/g3_sd_boot/stock_transition.sh report) || fail 'Could not verify the SD unmount.'
        if printf '%s\n' "$report" | grep -Fxq 'sd_mounts=none'; then
            printf 'stock_sdcard0=unmounted\n%s\n' "$report"
            return
        fi
        sleep 1
    done
    printf '%s\n' "$report"
    fail 'The SD card is still mounted.'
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

restore_stock_session() {
    result=$?
    trap - EXIT
    [ "$(cat /proc/sys/kernel/random/boot_id)" = "$boot_id" ] || exit "$result"
    if [ "$loaded" = 1 ]; then
        if /system/bin/kexec -u && [ "$(cat /sys/kernel/kexec_loaded)" = 0 ]; then
            printf 'normal_kexec_slot=cleared\n'
        else
            result=1
        fi
    fi
    if [ -n "$stock_video" ]; then
        if restore_stock_video; then
            printf 'stock_sdcard0=restored\n'
        else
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
# Re-check mounts right before handoff: large (e.g. 512 GB) exFAT G3VIDEO partitions can finish
# mounting via stock vold during the ~5s kexec -l window after the initial unmount_stock_video.
unmount_stock_video
/system/bin/sh /vendor/g3_sd_boot/stock_transition.sh -- /system/bin/kexec -e || fail 'Cleanup or SD handoff failed.'
fail 'kexec returned on stock.'
