#!/system/bin/sh
# Stage the profile-specific /.g3-android-<build> subtree on the user's G3ROOT ext4 partition
# from running stock mounts (rendered per build by the profile-aware provisioner).
# Usage: sh stage_sd_android.sh <root_uuid> <fixture_id> [resume_stage_name]
set -eu
set -o pipefail
export LC_ALL=C
umask 022

[ $# -ge 2 ] || { echo 'usage: stage_sd_android.sh <root_uuid> <fixture_id> [resume]' >&2; exit 2; }
root_uuid=$1
fixture_id=$2
resume=${3-}
init_sha256=34ef4e4241b054e1f083e32265d7a5a4ec32c8aeed9297dc692c5bac883013bb
stock_build=$(getprop ro.build.version.incremental)
[ "$stock_build" = '@EXPECTED_BUILD@' ] ||
    { printf 'SD staging failed: unexpected stock build %s\n' "${stock_build:-unknown}" >&2; exit 1; }
install=.g3-android-@EXPECTED_BUILD@
ram=/dev/g3-android-stage
copy_xattrs=/dev/g3-android-xattrs/copy
card=$ram/card
mounted=0

fail() {
    printf 'SD staging failed: %s\n' "$*" >&2
    exit 1
}

cleanup() {
    if [ "$mounted" = 1 ]; then
        umount "$card" || return 1
    fi
    rm -f "$ram"/stock.* "$ram"/sd.* "$ram/hardlinks"
    rmdir "$card" "$ram" 2>/dev/null || true
}

check_unmounted() {
    for table in /proc/self/mountinfo /proc/1/mountinfo; do
        while read -r mount_id parent_id device_number rest; do
            [ "$device_number" != "$devnum" ] || fail "G3ROOT already mounted in $table"
        done < "$table"
    done
}

check_mount() {
    grep -F " $devnum / $card $1," /proc/self/mountinfo | grep -F ' - ext4 ' >/dev/null ||
        fail "G3ROOT is not mounted $1"
}

check_stock_mount() {
    grep -E "^[^ ]+ $1 ext4 ro," /proc/mounts >/dev/null || fail "$1 is not stock read-only ext4"
    if grep -F " $1/" /proc/mounts >/dev/null; then
        fail "child mounts under $1"
    fi
}

fingerprint() (
    cd "$1"
    find system vendor -xdev -type f -exec sha256sum {} + | sort > "$2.files"
    find system vendor -xdev \( -type l -exec stat -c '%n|%N|symlink|%u|%g' {} + \) \
        -o -exec stat -c '%n|%N|%f|%u|%g|%t|%T' {} + | sort > "$2.stat"
    label_inventory > "$2.labels"
    other_xattrs > "$2.xattrs"
    hardlink_groups > "$2.links"
)

label_inventory() {
    find system vendor -xdev -exec ls -dZ {} + | sed -E 's/^([^ ]+) +/\1 /' | sort
}

other_xattrs() {
    find system vendor -xdev -exec /system/bin/toybox getfattr -h {} + |
        (
            path=
            while IFS= read -r line; do
                case "$line" in
                    '# file: '*) path=${line#\# file: } ;;
                    ''|security.selinux) ;;
                    *) printf '%s|%s\n' "$path" "$line" ;;
                esac
            done
        ) | sort
}

hardlink_groups() {
    find system vendor -xdev -type f -links +1 -exec stat -c '%d:%i|%n' {} + | sort |
        (
            previous=
            while IFS='|' read -r inode path; do
                if [ "$inode" != "$previous" ]; then
                    first=$path
                    previous=$inode
                else
                    printf '%s|%s\n' "$first" "$path"
                fi
            done
        ) | sort
}

make_dir() {
    mkdir -m "$2" "$stage/$1"
    chown "$3" "$stage/$1"
    chcon "u:object_r:$4:s0" "$stage/$1"
}

verify_root_layout() {
    [ "$(sha256sum "$stage/init" | cut -d ' ' -f 1)" = "$init_sha256" ] || fail 'copied init differs'
    [ -d "$stage/data" ] && [ ! -L "$stage/data" ] && [ -d "$stage/cache" ] && [ ! -L "$stage/cache" ] ||
        fail 'missing writable directories'
    [ "$(stat -c '%a:%u:%g' "$stage/data")" = 771:1000:1000 ] || fail 'invalid data metadata'
    [ "$(stat -c '%a:%u:%g' "$stage/cache")" = 770:1000:2001 ] || fail 'invalid cache metadata'
    for alias in bin etc sdcard default.prop product d bugreports odm/etc sbin/ueventd sbin/watchdogd; do
        [ -L "$stage/$alias" ] && [ "$(readlink "$stage/$alias")" = "$(readlink "/$alias")" ] ||
            fail "invalid root alias $alias"
    done
}

[ "$(id -u)" = 0 ] || fail 'requires existing root ADB'
[ "$stock_build" = '@EXPECTED_BUILD@' ] || fail 'unexpected stock build'
grep -q '^devtmpfs /dev devtmpfs ' /proc/mounts || fail 'expected RAM-backed staging under /dev'
[ -x "$copy_xattrs" ] || fail 'missing staged xattr helper'
check_stock_mount /system
check_stock_mount /vendor
test "$(sha256sum /init | cut -d ' ' -f 1)" = "$init_sha256" || fail 'unexpected stock init'

part=
for disk in /sys/class/block/mmcblk*; do
    [ -r "$disk/device/type" ] && [ "$(cat "$disk/device/type")" = SD ] || continue
    for node in "$disk"/mmcblk*p*; do
        [ -r "$node/partition" ] || continue
        candidate=/dev/block/${node##*/}
        info=$(blkid "$candidate") || continue
        case "$info" in
            *'LABEL="G3ROOT"'*'UUID="'"$root_uuid"'"'*'TYPE="ext4"'*)
                [ -z "$part" ] || fail 'duplicate G3ROOT UUID'
                part=$candidate
                devnum=$(cat "$node/dev")
                ;;
        esac
    done
done
[ -b "$part" ] || fail 'G3ROOT partition with expected UUID not found'
check_unmounted
boot_id=$(cat /proc/sys/kernel/random/boot_id)
mkdir -m 0700 "$ram"
trap cleanup EXIT
mkdir -m 0700 "$card"

mount -t ext4 -o ro,noload "$part" "$card"
mounted=1
check_mount ro
[ "$(cat "$card/g3-sd-proof")" = "$fixture_id" ] || fail 'unexpected fixture marker'
if [ -d "$card/$install" ]; then
    printf 'existing_installation=/%s (skipping fresh clone)\n' "$install"
    umount "$card"
    mounted=0
    exit 0
fi
available=$(df -k "$card" | tail -n 1 | tr -s ' ' | cut -d ' ' -f 4)
if [ -z "$resume" ]; then
    used=$(du -sk /system /vendor | cut -f 1 | paste -sd+ -)
    [ "$available" -gt "$((used + 65536))" ] || fail 'insufficient SD space for the copies'
fi
fingerprint / "$ram/stock"
umount "$card"
mounted=0
check_unmounted

mount -t ext4 -o rw,nosuid,nodev "$part" "$card"
mounted=1
check_mount rw
if [ -n "$resume" ]; then
    stage=$card/$resume
    [ -d "$stage" ] && [ ! -L "$stage" ] || fail 'missing staging tree'
else
    stage=$(mktemp -d "$card/.g3-android-build.XXXXXX")
    chmod 0755 "$stage"
    chcon u:object_r:rootfs:s0 "$stage"
    cp -a --preserve=all /system /vendor /init "$stage/"
    while IFS='|' read -r first path; do
        [ "$stage/$first" -ef "$stage/$path" ] || ln -f "$stage/$first" "$stage/$path"
    done < "$ram/stock.links"

    make_dir data 0771 1000:1000 system_data_file
    make_dir cache 0770 1000:2001 cache_file
    for dir in blackbox cali factory_data; do
        make_dir "$dir" 0755 0:0 system_data_file
    done
    for dir in acct config dev mnt proc storage sys tmp; do
        make_dir "$dir" 0755 0:0 rootfs
    done
    chmod 1777 "$stage/tmp"
fi

for source in /bin /etc /sdcard /default.prop /product /d /bugreports /odm /oem /init.environ.rc /init.devtmpfs.rc; do
    destination=$stage$source
    if [ ! -e "$destination" ] && [ ! -L "$destination" ]; then
        cp -a --preserve=all "$source" "$stage/"
    fi
done
if [ ! -d "$stage/sbin" ]; then
    make_dir sbin 0750 0:0 rootfs
fi
for entry in ueventd watchdogd; do
    if [ ! -L "$stage/sbin/$entry" ]; then
        cp -a --preserve=all "/sbin/$entry" "$stage/sbin/"
    fi
done

fingerprint "$stage" "$ram/sd"
for kind in files stat links; do
    cmp "$ram/stock.$kind" "$ram/sd.$kind" || fail "copied $kind differs from stock"
done
comm -23 "$ram/stock.labels" "$ram/sd.labels" > "$ram/stock.relabel"
while read -r context path; do
    case "$path" in
        system|system/*|vendor|vendor/*) chcon -h "$context" "$stage/$path" ;;
        *) fail "unexpected label path $path" ;;
    esac
done < "$ram/stock.relabel"
(cd "$stage"; label_inventory) > "$ram/sd.labels"
cmp "$ram/stock.labels" "$ram/sd.labels" || fail 'copied SELinux labels differ from stock'
"$copy_xattrs" --copy "$stage"
(cd "$stage"; other_xattrs) > "$ram/sd.xattrs"
cmp "$ram/stock.xattrs" "$ram/sd.xattrs" || fail 'unexpected non-SELinux xattrs'
verify_root_layout
mv "$stage" "$card/$install"
sync
umount "$card"
mounted=0
check_unmounted

mount -t ext4 -o ro,noload "$part" "$card"
mounted=1
check_mount ro
stage=$card/$install
verify_root_layout
(cd "$stage"; sha256sum -c "$ram/stock.files" >/dev/null)
(cd "$stage"; label_inventory) > "$ram/sd.labels"
cmp "$ram/stock.labels" "$ram/sd.labels" || fail 'remounted SELinux labels differ from stock'
"$copy_xattrs" --check "$stage"
umount "$card"
mounted=0
check_unmounted
[ "$(cat /proc/sys/kernel/random/boot_id)" = "$boot_id" ] || fail 'stock boot ID changed'
printf 'installed=/%s\nsd_remount_verified=1\nsd_unmounted=1\n' "$install"
