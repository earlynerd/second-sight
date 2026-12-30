# Sourced by the SD bootstrap after the verified G3ROOT mounts.
media_device=
for media_node in "${root_partition%/*}"/*; do
    [ "$media_node" != "$root_partition" ] && [ -r "$media_node/partition" ] || continue
    media_candidate=$(partition_device "$media_node") || continue
    [ -b "$media_candidate" ] || continue
    media_identity=$("$bb" blkid "$media_candidate" 2>/dev/null) || continue
    case "$media_identity" in
        *'LABEL="G3VIDEO"'*'TYPE="exfat"'*)
            [ -z "$media_device" ] || restart_stock SD_MEDIA_DUPLICATE
            media_device=$media_candidate ;;
    esac
done
[ -n "$media_device" ] || restart_stock SD_MEDIA_NOT_FOUND

"$bb" mkdir -p /dev/block/by-name || restart_stock SD_MEDIA_ALIAS_DIR_FAILED
media_alias=/dev/block/by-name/media
[ ! -e "$media_alias" ] && [ ! -L "$media_alias" ] || restart_stock SD_MEDIA_ALIAS_BUSY
"$bb" ln -s "$media_device" "$media_alias" || restart_stock SD_MEDIA_ALIAS_FAILED
[ -b "$media_alias" ] || restart_stock SD_MEDIA_ALIAS_INVALID

# Android sees the media policy through this temporary file mount.
/bin/sd-mount clone /g3-vold.fstab "$target/vendor/etc/fstab.e3t" || restart_stock SD_VOLD_FSTAB_FAILED
children="/vendor/etc/fstab.e3t $children"

# Wire SD-backed /dev/unrd aliases (cali_raw1, cali_raw2, factory_raw, env) to
# regular files under /cali/unrd/ so dji_config_store and dji_glasses work
# without internal eMMC. Existing cards get 1 MiB zero-filled files that the
# kernel unrd driver initializes with valid UNR0 headers on first open.
unrd_dir="$target/cali/unrd"
[ ! -L "$unrd_dir" ] || restart_stock SD_UNRD_DIR_LINK
"$bb" mkdir -p "$unrd_dir" || restart_stock SD_UNRD_DIR_FAILED
"$bb" chmod 0700 "$unrd_dir" || restart_stock SD_UNRD_DIR_FAILED
for unrd_name in cali_raw1 cali_raw2 factory_raw env; do
    unrd_file="$unrd_dir/$unrd_name.img"
    [ ! -L "$unrd_file" ] || restart_stock SD_UNRD_FILE_LINK
    if [ ! -f "$unrd_file" ]; then
        "$bb" dd if=/dev/zero of="$unrd_file" bs=65536 count=16 2>/dev/null || restart_stock SD_UNRD_INIT_FAILED
        "$bb" chmod 0600 "$unrd_file" || restart_stock SD_UNRD_INIT_FAILED
    fi
    unrd_alias="/dev/block/by-name/$unrd_name"
    [ ! -e "$unrd_alias" ] && [ ! -L "$unrd_alias" ] || restart_stock SD_UNRD_ALIAS_BUSY
    "$bb" ln -s "/cali/unrd/$unrd_name.img" "$unrd_alias" || restart_stock SD_UNRD_ALIAS_FAILED
done
report "SD_VOLD_MEDIA device=$media_device unrd=sd_cali"
