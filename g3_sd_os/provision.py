"""On-device SD card provisioning and Natartos SD-boot launcher installation over ADB."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

from .constants import (
    SD_UNRD_PARTITIONS,
    STOCK_INIT_BIN_SHA256,
    STOCK_VENDOR_UUID,
    profile_for_release,
    render_profile_script,
)
from .extract import adb_checked, adb_cmd, adb_shell_text, verify_stock_session
from .zig_tools import compile_static_aarch64


C_DIR = Path(__file__).with_name("c")
SCRIPTS_DIR = Path(__file__).with_name("scripts")


def detect_sd_card(adb: str = "adb", serial: str | None = None, transport: str | int | None = None) -> dict:
    """Inspect the removable SD card inserted in the goggles and report G3ROOT/G3VENDOR/G3VIDEO."""
    base = adb_cmd(adb, serial, transport)
    verify_stock_session(base, require_permissive=False)
    out = adb_shell_text(
        base,
        (
            "for disk in /sys/class/block/mmcblk*; do "
            "  [ -r \"$disk/device/type\" ] && [ \"$(cat \"$disk/device/type\")\" = SD ] || continue; "
            "  for node in \"$disk\"/mmcblk*p*; do "
            "    [ -r \"$node/partition\" ] || continue; "
            "    dev=/dev/block/${node##*/}; "
            "    pname=$(sed -n 's/^PARTNAME=//p' \"$node/uevent\" 2>/dev/null || true); "
            "    printf '%s|%s|%s\\n' \"$dev\" \"$pname\" \"$(blkid \"$dev\" 2>/dev/null || true)\"; "
            "  done; "
            "done"
        ),
    )
    info: dict[str, dict] = {}
    for line in out.splitlines():
        parts = line.split("|", 2)
        if len(parts) != 3:
            continue
        dev, partname, blkid = parts
        uuid = ""
        if 'UUID="' in blkid:
            uuid = blkid.split('UUID="', 1)[1].split('"', 1)[0]
        matched = None
        for label in ("G3ROOT", "G3VENDOR", "G3VIDEO", "NATARTOS"):
            if f'LABEL="{label}"' in blkid or partname == label:
                matched = label
                break
        if matched is None and uuid.lower() == STOCK_VENDOR_UUID.lower():
            matched = "G3VENDOR"
        if matched:
            info[matched] = {"device": dev, "partname": partname, "uuid": uuid, "blkid": blkid}
    return info


def format_sd_card(
    *,
    root_gib: int = 6,
    vendor_mib: int = 512,
    root_uuid: str | None = None,
    yes: bool = False,
    adb: str = "adb",
    serial: str | None = None,
    transport: str | int | None = None,
) -> dict:
    """Partition and format a removable SD card inside the goggles (strictly SD host only, never eMMC)."""
    if root_gib < 4:
        raise ValueError("--root-gib must be at least 4 GiB")
    if vendor_mib < 256:
        raise ValueError("--vendor-mib must be at least 256 MiB")
    if root_uuid:
        root_uuid = str(UUID(root_uuid))

    base = adb_cmd(adb, serial, transport)
    verify_stock_session(base, require_permissive=True)

    # Identify the removable SD card strictly via the external SD controller (f9304000.dwsd0)
    probe = adb_shell_text(
        base,
        (
            "set -eu; "
            "sd_host=/sys/bus/platform/devices/f9304000.dwsd0/mmc_host; "
            "found=''; "
            "for disk in \"$sd_host\"/mmc*/mmc*:*/block/mmcblk*; do "
            "  [ -d \"$disk\" ] || continue; "
            "  [ \"$(cat \"$disk/device/type\" 2>/dev/null || true)\" = SD ] || continue; "
            "  [ -z \"$found\" ] || { echo 'MULTIPLE_SD' >&2; exit 1; }; "
            "  found=\"${disk##*/}|$(cat \"$disk/size\")\"; "
            "done; "
            "[ -n \"$found\" ] || { echo 'NO_SD' >&2; exit 1; }; "
            "echo \"$found\""
        ),
    )
    disk_name, sectors_str = probe.split("|", 1)
    sectors = int(sectors_str)
    gib_total = (sectors * 512) / (1024 ** 3)
    min_needed_gib = 0.064 + root_gib + (vendor_mib / 1024.0) + 1.0
    if gib_total < min_needed_gib:
        raise RuntimeError(
            f"SD card /dev/block/{disk_name} is too small ({gib_total:.1f} GiB; need >= {min_needed_gib:.1f} GiB)."
        )

    if not yes:
        raise RuntimeError(
            f"Refusing to wipe /dev/block/{disk_name} ({gib_total:.1f} GiB) without --yes. "
            f"Re-run with --yes to create GPT partitions: "
            f"p1 NATARTOS (64 MiB FAT32), p2 G3ROOT ({root_gib} GiB ext4), "
            f"p3 G3VIDEO (exFAT remainder), p4 G3VENDOR ({vendor_mib} MiB ext4 UUID {STOCK_VENDOR_UUID})."
        )

    print(
        f"Formatting removable SD card /dev/block/{disk_name} ({gib_total:.1f} GiB): "
        f"NATARTOS 64M | G3ROOT {root_gib}G | G3VIDEO rest | G3VENDOR {vendor_mib}M ...",
        flush=True,
    )
    # Compute exact 1 MiB-aligned 512-byte sector ranges (avoids sgdisk relative-size quirks)
    mib = 2048
    p1_start = mib
    p1_end = p1_start + 64 * mib - 1
    p2_start = p1_end + 1
    p2_end = p2_start + root_gib * 1024 * mib - 1
    last_usable = ((sectors - 64) // mib) * mib - 1
    p4_end = last_usable
    p4_start = p4_end - vendor_mib * mib + 1
    p3_start = p2_end + 1
    p3_end = p4_start - 1
    if p3_end <= p3_start:
        raise RuntimeError("Computed G3VIDEO partition size is non-positive")

    uuid_flag = f"-U '{root_uuid}'" if root_uuid else ""
    out = adb_shell_text(
        base,
        (
            "set -eu; "
            f"disk=/dev/block/{disk_name}; "
            f"[ \"$(cat /sys/block/{disk_name}/device/type)\" = SD ]; "
            # Unmount sdcard0 via vold if mounted
            "if grep -q ' /mnt/media_rw/sdcard0 ' /proc/1/mountinfo; then "
            "  /system/bin/test_hal_storage -c '0 volume unmount sdcard0' || true; "
            "  sleep 2; "
            "fi; "
            # Verify no partition of this SD disk is still mounted
            f"for devf in /sys/block/{disk_name}/dev /sys/block/{disk_name}/{disk_name}p*/dev; do "
            "  [ -f \"$devf\" ] || continue; "
            "  majmin=$(cat \"$devf\"); "
            "  if grep -q \" $majmin \" /proc/1/mountinfo; then "
            "    echo \"SD partition $majmin is still mounted!\" >&2; exit 1; "
            "  fi; "
            "done; "
            "dd if=/dev/zero of=\"$disk\" bs=1048576 count=2 2>/dev/null || true; "
            f"/system/bin/sgdisk --clear "
            f"  --new=1:{p1_start}:{p1_end} --typecode=1:0FC63DAF-8483-4772-8E79-3D69D8477DE4 --change-name=1:NATARTOS "
            f"  --new=2:{p2_start}:{p2_end} --typecode=2:0FC63DAF-8483-4772-8E79-3D69D8477DE4 --change-name=2:G3ROOT "
            f"  --new=3:{p3_start}:{p3_end} --typecode=3:EBD0A0A2-B9E5-4433-87C0-68B6B72699C7 --change-name=3:G3VIDEO "
            f"  --new=4:{p4_start}:{p4_end} --typecode=4:0FC63DAF-8483-4772-8E79-3D69D8477DE4 --change-name=4:G3VENDOR "
            "  \"$disk\"; "
            "/system/bin/blockdev --rereadpt \"$disk\" || true; "
            "for i in 1 2 3 4 5 6 7 8; do "
            f"  [ -b \"${{disk}}p1\" ] && [ -b \"${{disk}}p2\" ] && [ -b \"${{disk}}p3\" ] && [ -b \"${{disk}}p4\" ] && break; "
            "  sleep 1; "
            "done; "
            "[ -b \"${disk}p4\" ] || { echo 'Partition nodes did not appear' >&2; exit 1; }; "
            "/system/bin/newfs_msdos -F 32 -L NATARTOS \"${disk}p1\"; "
            f"/system/bin/mkfs.ext4 -F -L G3ROOT {uuid_flag} \"${{disk}}p2\"; "
            "/system/bin/mkexfatfs -n G3VIDEO \"${disk}p3\"; "
            f"/system/bin/mkfs.ext4 -F -L G3VENDOR -U '{STOCK_VENDOR_UUID}' \"${{disk}}p4\"; "
            "sync; "
            "echo format_sd=ok"
        ),
        timeout=180,
    )
    print(out)
    return detect_sd_card(adb=adb, serial=serial, transport=transport)


def provision_sd_card(
    bundle_dir: Path,
    *,
    zig: Path,
    adb: str = "adb",
    serial: str | None = None,
    transport: str | int | None = None,
) -> None:
    """Clone stock /system, /vendor, /init, /cali, /factory_data onto G3ROOT & G3VENDOR and install SD configs."""
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    profile = profile_for_release(manifest["stock_release"])
    sd = manifest["sd_android"]
    root_uuid = str(UUID(sd["root_uuid"]))
    fixture_id = sd["fixture_id"]
    rc_path = sd["rc_path"]
    subtree_name = profile.subtree_name

    base = adb_cmd(adb, serial, transport)
    session = verify_stock_session(base, require_permissive=True)
    if session["profile"] != profile:
        raise RuntimeError(
            f"Bundle targets build {profile.build_incremental} ({profile.firmware_version}), "
            f"but connected goggles are on build {session['profile'].build_incremental}"
        )

    # Check card has G3ROOT with the exact UUID this bundle was built for
    card = detect_sd_card(adb=adb, serial=serial, transport=transport)
    if "G3ROOT" not in card or card["G3ROOT"]["uuid"].lower() != root_uuid.lower():
        raise RuntimeError(
            f"G3ROOT partition with UUID {root_uuid} not found on SD card (detected: {card}). "
            "Ensure the card is partitioned with ext4 G3ROOT, ext4 G3VENDOR, and exFAT G3VIDEO."
        )
    if "G3VENDOR" not in card:
        raise RuntimeError("Missing G3VENDOR ext4 partition on SD card.")

    # Ensure g3-sd-proof fixture marker exists on G3ROOT
    g3root_dev = card["G3ROOT"]["device"]
    adb_shell_text(
        base,
        (
            "set -eu; mkdir -p /dev/g3-proof-mnt; "
            "trap 'umount /dev/g3-proof-mnt 2>/dev/null || true; rmdir /dev/g3-proof-mnt 2>/dev/null || true' EXIT; "
            f"mount -t ext4 -o rw,nosuid,nodev '{g3root_dev}' /dev/g3-proof-mnt; "
            f"printf '%s\\n' '{fixture_id}' > /dev/g3-proof-mnt/g3-sd-proof; "
            "sync; umount /dev/g3-proof-mnt; rmdir /dev/g3-proof-mnt; trap - EXIT"
        ),
        timeout=30,
    )

    # 1. Stage the build-specific /.g3-android-<build> subtree on G3ROOT from running stock mounts (if not already present)
    with TemporaryDirectory() as tmp:
        xattr_bin = Path(tmp) / "copy_xattrs"
        compile_static_aarch64(zig, C_DIR / "stage_sd_android_xattrs.c", xattr_bin)
        adb_shell_text(base, "mkdir -p /dev/g3-android-xattrs && chmod 0700 /dev/g3-android-xattrs")
        adb_checked(base, "push", str(xattr_bin), "/dev/g3-android-xattrs/copy", timeout=30)
        adb_shell_text(base, "chmod 0700 /dev/g3-android-xattrs/copy")

        stage_local = Path(tmp) / "stage_sd_android.sh"
        stage_local.write_bytes(render_profile_script("stage_sd_android.sh", profile))
        adb_checked(base, "push", str(stage_local), "/dev/g3-android-xattrs/stage.sh", timeout=20)

    print("Cloning stock /system, /vendor, /init onto G3ROOT (preserving hashes, labels, and xattrs) ...")
    stage_out = adb_shell_text(
        base,
        f"sh /dev/g3-android-xattrs/stage.sh '{root_uuid}' '{fixture_id}'",
        timeout=300,
    )
    print(stage_out)
    adb_shell_text(base, "rm -rf /dev/g3-android-xattrs")

    # 2. Populate G3VENDOR ext4 partition from stock /vendor (with exact STOCK_VENDOR_UUID)
    g3vendor_dev = card["G3VENDOR"]["device"]
    if card["G3VENDOR"]["uuid"].lower() != STOCK_VENDOR_UUID.lower():
        raise RuntimeError(
            f"G3VENDOR UUID must be {STOCK_VENDOR_UUID} (found {card['G3VENDOR']['uuid']!r}). "
            f"Format/tune G3VENDOR with `mkfs.ext4 -L G3VENDOR -U {STOCK_VENDOR_UUID}`."
        )
    print("Cloning stock /vendor into G3VENDOR ext4 partition ...")
    adb_shell_text(
        base,
        (
            "set -eu; mkdir -p /dev/g3-vstage; "
            "trap 'umount /dev/g3-vstage 2>/dev/null || true; rmdir /dev/g3-vstage 2>/dev/null || true' EXIT; "
            f"mount -t ext4 -o rw,nosuid,nodev '{g3vendor_dev}' /dev/g3-vstage; "
            "if [ ! -f /dev/g3-vstage/build.prop ]; then cp -a --preserve=all /vendor/. /dev/g3-vstage/; fi; "
            "sync; umount /dev/g3-vstage; rmdir /dev/g3-vstage; trap - EXIT"
        ),
        timeout=180,
    )

    # 3. Copy stock /cali and /factory_data into G3ROOT and deploy generated fstab.e3t, init.mount.rc, sdsvc.x
    print("Deploying board-data copies (/cali, /factory_data) and generated SD configs ...")
    adb_shell_text(base, "rm -rf /dev/g3-android-config && mkdir -m 0700 /dev/g3-android-config")
    for local_name, remote_name in (
        ("fstab.e3t", "fstab.e3t"),
        ("init.mount.rc", "init.mount.rc"),
        (rc_path, rc_path),
    ):
        adb_checked(base, "push", str(bundle_dir / local_name), f"/dev/g3-android-config/{remote_name}", timeout=20)

    fstab_hash = sha256((bundle_dir / "fstab.e3t").read_bytes()).hexdigest()
    early_hash = sha256((bundle_dir / "init.mount.rc").read_bytes()).hexdigest()
    rc_hash = sha256((bundle_dir / rc_path).read_bytes()).hexdigest()

    deploy_out = adb_shell_text(
        base,
        (
            "set -eu; "
            "card=/dev/g3-android-config/card; mkdir -p \"$card\"; "
            "trap 'umount \"$card\" 2>/dev/null || true; rm -rf /dev/g3-android-config' EXIT; "
            f"mount -t ext4 -o rw,nosuid,nodev '{g3root_dev}' \"$card\"; "
            f"root=\"$card/{subtree_name}\"; "
            f"[ \"$(sha256sum \"$root/init\" | cut -d ' ' -f 1)\" = '{STOCK_INIT_BIN_SHA256}' ]; "
            "for d in cali factory_data; do "
            "  if [ -z \"$(find \"$root/$d\" -mindepth 1 -maxdepth 1 -print)\" ]; then "
            "    cp -a --preserve=all \"/$d/.\" \"$root/$d/\"; "
            "  fi; "
            "done; "
            # Clone stock /dev/block/by-name/{cali_raw1,cali_raw2,factory_raw,env} read-only
            # into SD files under /cali/unrd/ so SD OS inherits real factory diopter/proximity
            # calibration and dji_config_store has working SD-local unrd backing (never eMMC).
            "mkdir -m 0700 -p \"$root/cali/unrd\"; "
            f"for u in {' '.join(SD_UNRD_PARTITIONS)}; do "
            "  if [ ! -f \"$root/cali/unrd/$u.img\" ] && [ -b \"/dev/block/by-name/$u\" ]; then "
            "    cat \"/dev/block/by-name/$u\" > \"$root/cali/unrd/$u.img\"; "
            "    chmod 0600 \"$root/cali/unrd/$u.img\"; "
            "  fi; "
            "done; "
            # Seed SD /data from stock /data on fresh cards (preserves user settings, skips tutorial,
            # and ensures /data/dji exists) while excluding transient/host/hook artifacts.
            "if [ ! -d \"$root/data/dji\" ]; then "
            "  for item in /data/* /data/.[!.]*; do "
            "    [ -e \"$item\" ] || continue; "
            "    base=${item#/data/}; "
            "    case \"$base\" in "
            "      lost+found|local|remote_cache|tombstones|anr|natartos|g3_pull|disp_fifo|dnsmasq.pid|"
            "      lastframe.bin|screendesk_1920.bmp|Chart.bmp|backtrace_dump|output.txt|"
            "      .natartos_disabled|.g3_sd_boot_disabled|g3_sd_boot.log|g3_sd_boot) continue ;; "
            "    esac; "
            "    rm -rf \"$root/data/$base\"; "
            "    cp -a --preserve=all \"$item\" \"$root/data/$base\"; "
            "  done; "
            "  rm -rf \"$root/data/dji/natartos-boot\" \"$root/data/dji/natartos_boot_probe.log\"; "
            "  mkdir -p \"$root/data/dji/cfg\" \"$root/data/local/tmp\" \"$root/data/tombstones\" \"$root/data/anr\"; "
            "fi; "
            "cat /dev/g3-android-config/fstab.e3t > \"$root/vendor/etc/fstab.e3t\"; "
            "chmod 0644 \"$root/vendor/etc/fstab.e3t\"; chcon u:object_r:vendor_configs_file:s0 \"$root/vendor/etc/fstab.e3t\"; "
            "cat /dev/g3-android-config/init.mount.rc > \"$root/system/etc/mount/init.mount.rc\"; "
            "chmod 0644 \"$root/system/etc/mount/init.mount.rc\"; chcon u:object_r:system_file:s0 \"$root/system/etc/mount/init.mount.rc\"; "
            f"cat \"/dev/g3-android-config/{rc_path}\" > \"$root/{rc_path}\"; "
            f"chmod 0644 \"$root/{rc_path}\"; chcon u:object_r:rootfs:s0 \"$root/{rc_path}\"; "
            "sync; umount \"$card\"; "
            f"mount -t ext4 -o ro,noload,nodev '{g3root_dev}' \"$card\"; "
            f"[ \"$(sha256sum \"$root/vendor/etc/fstab.e3t\" | cut -d ' ' -f 1)\" = '{fstab_hash}' ]; "
            f"[ \"$(sha256sum \"$root/system/etc/mount/init.mount.rc\" | cut -d ' ' -f 1)\" = '{early_hash}' ]; "
            f"[ \"$(sha256sum \"$root/{rc_path}\" | cut -d ' ' -f 1)\" = '{rc_hash}' ]; "
            "umount \"$card\"; rm -rf /dev/g3-android-config; trap - EXIT; "
            f"echo 'sd_provision_verified=1 rc={rc_path}'"
        ),
        timeout=120,
    )
    print(deploy_out)


def install_launcher(
    launcher_dir: Path,
    *,
    adb: str = "adb",
    serial: str | None = None,
    transport: str | int | None = None,
) -> None:
    """Install the built Natartos SD-boot launcher into /vendor/natartos/ on a supported stock build."""
    stage_dir = launcher_dir / "vendor-stage"
    mod_so = launcher_dir / "mods" / "mod_sd_boot.so"
    if not (stage_dir / "payload.sha256").is_file() or not mod_so.is_file():
        raise FileNotFoundError(f"Incomplete launcher package at {launcher_dir}")

    base = adb_cmd(adb, serial, transport)
    session = verify_stock_session(base, require_permissive=True)
    stock_build = session["profile"].build_incremental

    # Confirm Natartos is installed before touching /vendor/natartos
    has_natartos = adb_shell_text(base, "[ -d /vendor/natartos/mods ] && [ -d /vendor/natartos/enabled ] && echo OK || echo MISSING")
    if has_natartos != "OK":
        raise RuntimeError("Natartos does not appear to be installed under /vendor/natartos/. Install Natartos first.")

    # Stage everything to RAM first, then atomically copy to /vendor and remount ro
    adb_shell_text(base, "rm -rf /dev/g3-sd-boot-install && mkdir -m 0700 /dev/g3-sd-boot-install")
    for item in sorted(stage_dir.iterdir()):
        adb_checked(base, "push", str(item), f"/dev/g3-sd-boot-install/{item.name}", timeout=120)
    adb_checked(base, "push", str(mod_so), "/dev/g3-sd-boot-install/mod_sd_boot.so", timeout=30)

    print("Installing launcher into /vendor/natartos/sd-boot and /vendor/natartos/mods ...")
    out = adb_shell_text(
        base,
        (
            "set -eu; "
            f"[ \"$(getprop ro.build.version.incremental)\" = {stock_build} ]; "
            "[ \"$(cat /sys/kernel/kexec_loaded)\" = 0 ]; "
            "src=/dev/g3-sd-boot-install; "
            "(cd \"$src\" && sha256sum -c payload.sha256); "
            "mount -o remount,rw /vendor; "
            "trap 'mount -o remount,ro /vendor; rm -rf /dev/g3-sd-boot-install' EXIT; "
            "mkdir -m 0700 -p /vendor/natartos/sd-boot; "
            "for f in Image retail-ram.dtb rootfs.cpio.gz bootargs root_uuid g3_sd_boot stop_stock_mic_dma run.sh request.sh stock_transition.sh; do "
            "  cat \"$src/$f\" > \"/vendor/natartos/sd-boot/$f\"; "
            "done; "
            "chmod 0700 /vendor/natartos/sd-boot/g3_sd_boot /vendor/natartos/sd-boot/stop_stock_mic_dma "
            "/vendor/natartos/sd-boot/run.sh /vendor/natartos/sd-boot/request.sh /vendor/natartos/sd-boot/stock_transition.sh; "
            "(cd /vendor/natartos/sd-boot && sha256sum -c \"$src/payload.sha256\"); "
            "cat \"$src/payload.sha256\" > /vendor/natartos/sd-boot/payload.sha256; "
            "(cd /vendor/natartos/sd-boot && sha256sum -c payload.sha256); "
            "cat \"$src/mod_sd_boot.so\" > /vendor/natartos/mods/mod_sd_boot.so; "
            "chmod 0644 /vendor/natartos/mods/mod_sd_boot.so; "
            ": > /vendor/natartos/enabled/mod_sd_boot.so; "
            "sync; "
            "mount -o remount,ro /vendor; "
            "rm -rf /dev/g3-sd-boot-install; "
            "trap - EXIT; "
            "grep ' /vendor ' /proc/self/mountinfo"
        ),
        timeout=120,
    )
    print(out)
    print("Launcher installed! Select 'Arm SD OS boot' then 'Boot SD OS' in the Natartos More menu.")
