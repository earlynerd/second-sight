"""Install/uninstall standalone card-present SD OS auto-boot with Back-button cancel.

Installs:
  - /vendor/lib64/gps.default.stock.so  (factory GPS HAL, hash-verified 57a7043d... FIRST)
  - /vendor/lib64/gps.default.so        (clean-room ELF-verified Stage-1 passthrough proxy)
  - /vendor/g3_sd_boot/                 (Stage-2 autoboot binary, autoboot.sh, stock_transition.sh,
                                         stop_stock_mic_dma, verified Image/DTB/initrd/bootargs/UUID/selinux_phys)

Policy on cold boot:
  - No matching G3ROOT SD card inserted -> stays 100% stock Enforcing.
  - Back button pressed/held during boot or 3s grace window -> stays 100% stock Enforcing.
  - /data/.g3_sd_boot_disabled present -> stays 100% stock Enforcing.
  - Verified G3ROOT SD card inserted and Back not pressed -> boots straight into SD OS via kexec.
"""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from uuid import UUID

from .constants import (
    DT_EMMC,
    DT_SD,
    KERNEL_PHYS_START,
    KEXEC_MEM_MAX,
    KEXEC_MEM_MIN,
    STOCK_GPS_HAL_SHA256,
    profile_for_release,
    render_profile_script,
)
from .extract import adb_checked, adb_cmd, adb_shell_text, verify_stock_session
from .fdt import parse_fdt
from .kallsyms import decode_kallsyms
from .zig_tools import compile_gps_proxy_aarch64, compile_static_aarch64


C_DIR = Path(__file__).with_name("c")
SCRIPTS_DIR = Path(__file__).with_name("scripts")
BOOT_FILES = ("Image", "retail-ram.dtb", "rootfs.cpio.gz")

GPS_MAIN = "/vendor/lib64/gps.default.so"
GPS_STOCK = "/vendor/lib64/gps.default.stock.so"
AUTOBOOT_DIR = "/vendor/g3_sd_boot"
PAYLOAD_DIR = "/data/g3_sd_boot"


def _remote_sha256(base: list[str], path: str) -> str | None:
    out = adb_shell_text(
        base,
        f"if [ -f '{path}' ]; then sha256sum '{path}' | cut -d ' ' -f 1; else echo MISSING; fi",
    )
    return None if out == "MISSING" else out.strip().lower()


def _resolve_selinux_phys(manifest: dict, bundle_dir: Path) -> str:
    phys = manifest.get("kernel", {}).get("selinux_state_phys")
    if phys:
        return str(phys)
    # Fallback for bundles built before selinux_state_phys was added to manifest.json
    img = (bundle_dir / "Image").read_bytes()
    sm = decode_kallsyms(img)
    return hex(KERNEL_PHYS_START + sm.offset("selinux_state"))


def install_autoboot(
    bundle_dir: Path,
    *,
    zig: Path,
    replace_hook: bool = False,
    backup_dir: Path | None = None,
    adb: str = "adb",
    serial: str | None = None,
    transport: str | int | None = None,
) -> None:
    """Install standalone card-present SD OS auto-boot (with Back-button cancel) onto /vendor."""
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    profile = profile_for_release(manifest.get("stock_release", ""))
    if manifest.get("load_window") != {"start": KEXEC_MEM_MIN, "end_inclusive": KEXEC_MEM_MAX}:
        raise ValueError("Unexpected kexec load window in bundle manifest")

    bootargs = manifest["bootargs"]
    if (
        not re.fullmatch(r"[ -~]{1,2047}", bootargs)
        or f"g3_attempt={manifest['attempt']}" not in bootargs.split()
        or "rdinit=/init" not in bootargs.split()
    ):
        raise ValueError("Invalid bootargs in bundle manifest")

    root_uuid = str(UUID(manifest["sd_android"]["root_uuid"]))
    selinux_phys = _resolve_selinux_phys(manifest, bundle_dir)

    payloads: dict[str, bytes] = {}
    for name in BOOT_FILES:
        data = (bundle_dir / name).read_bytes()
        expected = manifest["files"][name]
        if len(data) != expected["bytes"] or sha256(data).hexdigest() != expected["sha256"]:
            raise ValueError(f"{name} does not match bundle manifest")
        payloads[name] = data

    # Safety re-checks before touching /vendor
    nodes = parse_fdt(payloads["retail-ram.dtb"])
    if nodes[DT_EMMC]["props"].get("status") != b"disabled\0" or nodes[DT_SD]["props"].get("status") != b"okay\0":
        raise ValueError("DTB safety check failed: internal eMMC must be disabled and SD enabled")
    if nodes["/chosen"]["props"].get("bootargs") != bootargs.encode("ascii") + b"\0":
        raise ValueError("DTB /chosen/bootargs differs from manifest")
    guard = manifest["kernel"]["patches"]["emmc_tuning_save_guard"]
    guard_off = int(guard["image_offset"], 16)
    if payloads["Image"][guard_off:guard_off + 8] != bytes(8):
        raise ValueError("Kernel safety check failed: eMMC tuning-save callback is not cleared")

    payloads["bootargs"] = (bootargs + "\n").encode("ascii")
    payloads["root_uuid"] = (root_uuid + "\n").encode("ascii")
    payloads["selinux_phys"] = (selinux_phys + "\n").encode("ascii")

    base = adb_cmd(adb, serial, transport)
    session = verify_stock_session(base, require_permissive=True)
    if session["profile"] != profile:
        raise RuntimeError(
            f"Bundle targets build {profile.build_incremental} ({profile.firmware_version}), "
            f"but connected goggles are on build {session['profile'].build_incremental}"
        )

    # Compile & ELF-verify Stage-1 proxy + Stage-2 worker + stop_stock_mic_dma
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        proxy_path = work / "gps.default.so"
        worker_path = work / "autoboot"
        mic_path = work / "stop_stock_mic_dma"

        proxy_bytes = compile_gps_proxy_aarch64(zig, C_DIR / "gps_autoboot_proxy.c", proxy_path)
        proxy_sha = sha256(proxy_bytes).hexdigest()
        worker_bytes = compile_static_aarch64(
            zig,
            C_DIR / "autoboot_worker.c",
            worker_path,
            extra_flags=(f'-DEXPECTED_RELEASE="{profile.kernel_release}"',),
        )
        worker_sha = sha256(worker_bytes).hexdigest()
        mic_bytes = compile_static_aarch64(zig, C_DIR / "stop_stock_mic_dma.c", mic_path)
        mic_sha = sha256(mic_bytes).hexdigest()

        # Check current /vendor/lib64/gps.default.so state fail-closed
        cur_gps_sha = _remote_sha256(base, GPS_MAIN)
        cur_stock_sha = _remote_sha256(base, GPS_STOCK)

        if cur_gps_sha == STOCK_GPS_HAL_SHA256:
            if cur_stock_sha is not None and cur_stock_sha != STOCK_GPS_HAL_SHA256:
                raise RuntimeError(f"Unexpected {GPS_STOCK} hash ({cur_stock_sha}); refusing to install.")
        elif cur_gps_sha == proxy_sha and cur_stock_sha == STOCK_GPS_HAL_SHA256:
            pass  # Upgrading existing Second Sight autoboot install
        elif cur_stock_sha == STOCK_GPS_HAL_SHA256 and replace_hook:
            if backup_dir:
                backup_dir.mkdir(parents=True, exist_ok=True)
                old_hook = adb_checked(base, "exec-out", f"cat '{GPS_MAIN}'", timeout=20)
                bak_file = backup_dir / f"gps.default.prev.{sha256(old_hook).hexdigest()[:12]}.so"
                bak_file.write_bytes(old_hook)
                print(f"Backed up existing {GPS_MAIN} -> {bak_file}", flush=True)
        else:
            raise RuntimeError(
                f"Existing non-stock {GPS_MAIN} detected ({cur_gps_sha}). "
                "Pass --replace-hook (and optional --backup-dir) to replace it while preserving factory gps.default.stock.so."
            )

        # Stage everything to RAM first
        adb_shell_text(base, "rm -rf /dev/g3-autoboot-stage && mkdir -m 0700 /dev/g3-autoboot-stage")
        for name, blob in payloads.items():
            local_f = work / name
            local_f.write_bytes(blob)
            adb_checked(base, "push", str(local_f), f"/dev/g3-autoboot-stage/{name}", timeout=120)

        checksums = "".join(
            f"{sha256(payloads[name]).hexdigest()}  {name}\n"
            for name in ("Image", "retail-ram.dtb", "rootfs.cpio.gz", "bootargs", "root_uuid")
        )
        (work / "payload.sha256").write_bytes(checksums.encode("ascii"))
        adb_checked(base, "push", str(work / "payload.sha256"), "/dev/g3-autoboot-stage/payload.sha256", timeout=20)

        for src_name, dst_name in (("autoboot.sh", "autoboot.sh"), ("stock_transition.sh", "stock_transition.sh")):
            local_s = work / dst_name
            local_s.write_bytes(render_profile_script(src_name, profile))
            adb_checked(base, "push", str(local_s), f"/dev/g3-autoboot-stage/{dst_name}", timeout=20)

        adb_checked(base, "push", str(worker_path), "/dev/g3-autoboot-stage/autoboot", timeout=30)
        adb_checked(base, "push", str(mic_path), "/dev/g3-autoboot-stage/stop_stock_mic_dma", timeout=30)
        adb_checked(base, "push", str(proxy_path), "/dev/g3-autoboot-stage/gps.default.so", timeout=20)

        print(
            f"Installing card-present auto-boot into {AUTOBOOT_DIR} "
            f"(G3ROOT UUID={root_uuid}, selinux_phys={selinux_phys}) ...",
            flush=True,
        )
        out = adb_shell_text(
            base,
            (
                "set -eu; "
                f"[ \"$(getprop ro.build.version.incremental)\" = {profile.build_incremental} ]; "
                "[ \"$(cat /sys/kernel/kexec_loaded)\" = 0 ]; "
                "src=/dev/g3-autoboot-stage; "
                "(cd \"$src\" && sha256sum -c payload.sha256); "
                f"[ \"$(sha256sum \"$src/autoboot\" | cut -d ' ' -f 1)\" = '{worker_sha}' ]; "
                f"[ \"$(sha256sum \"$src/stop_stock_mic_dma\" | cut -d ' ' -f 1)\" = '{mic_sha}' ]; "
                f"[ \"$(sha256sum \"$src/gps.default.so\" | cut -d ' ' -f 1)\" = '{proxy_sha}' ]; "
                "mount -o remount,rw /vendor; "
                "trap 'mount -o remount,ro /vendor; rm -rf /dev/g3-autoboot-stage' EXIT; "
                # CRITICAL INVARIANT: ensure factory gps.default.stock.so exists and matches 57a7043d... FIRST
                f"if [ ! -f '{GPS_STOCK}' ]; then "
                f"  cp '{GPS_MAIN}' '{GPS_STOCK}.tmp'; "
                f"  chmod 0644 '{GPS_STOCK}.tmp'; chown root:root '{GPS_STOCK}.tmp'; "
                f"  chcon u:object_r:vendor_file:s0 '{GPS_STOCK}.tmp' 2>/dev/null || true; "
                f"  mv -f '{GPS_STOCK}.tmp' '{GPS_STOCK}'; "
                "  sync; "
                "fi; "
                f"[ \"$(sha256sum '{GPS_STOCK}' | cut -d ' ' -f 1)\" = '{STOCK_GPS_HAL_SHA256}' ]; "
                # Install 31.5 MB payload onto /data/g3_sd_boot (leaves /vendor footprint < 100 KB)
                f"mkdir -m 0700 -p '{PAYLOAD_DIR}'; chown root:root '{PAYLOAD_DIR}'; "
                "for f in Image retail-ram.dtb rootfs.cpio.gz bootargs root_uuid; do "
                f"  cp \"$src/$f\" '{PAYLOAD_DIR}/'\"$f.tmp\"; "
                f"  chmod 0600 '{PAYLOAD_DIR}/'\"$f.tmp\"; chown root:root '{PAYLOAD_DIR}/'\"$f.tmp\"; "
                f"  mv -f '{PAYLOAD_DIR}/'\"$f.tmp\" '{PAYLOAD_DIR}/'\"$f\"; "
                "done; "
                # Install tiny binaries, scripts, selinux_phys, and root-of-trust payload.sha256 on /vendor
                f"mkdir -m 0700 -p '{AUTOBOOT_DIR}'; chown root:root '{AUTOBOOT_DIR}'; "
                f"chcon u:object_r:vendor_file:s0 '{AUTOBOOT_DIR}' 2>/dev/null || true; "
                "for f in selinux_phys payload.sha256 autoboot stop_stock_mic_dma autoboot.sh stock_transition.sh; do "
                f"  cp \"$src/$f\" '{AUTOBOOT_DIR}/'\"$f.tmp\"; "
                f"  chown root:root '{AUTOBOOT_DIR}/'\"$f.tmp\"; "
                f"  chcon u:object_r:vendor_file:s0 '{AUTOBOOT_DIR}/'\"$f.tmp\" 2>/dev/null || true; "
                f"  mv -f '{AUTOBOOT_DIR}/'\"$f.tmp\" '{AUTOBOOT_DIR}/'\"$f\"; "
                "done; "
                f"chmod 0600 '{AUTOBOOT_DIR}'/selinux_phys '{AUTOBOOT_DIR}'/payload.sha256; "
                f"chmod 0700 '{AUTOBOOT_DIR}'/autoboot '{AUTOBOOT_DIR}'/stop_stock_mic_dma '{AUTOBOOT_DIR}'/autoboot.sh '{AUTOBOOT_DIR}'/stock_transition.sh; "
                f"(cd '{PAYLOAD_DIR}' && sha256sum -c '{AUTOBOOT_DIR}/payload.sha256'); "
                # Atomically install Stage-1 GPS passthrough proxy
                f"cp \"$src/gps.default.so\" '{GPS_MAIN}.tmp'; "
                f"chmod 0644 '{GPS_MAIN}.tmp'; chown root:root '{GPS_MAIN}.tmp'; "
                f"chcon u:object_r:vendor_file:s0 '{GPS_MAIN}.tmp' 2>/dev/null || true; "
                f"mv -f '{GPS_MAIN}.tmp' '{GPS_MAIN}'; "
                f"[ \"$(sha256sum '{GPS_MAIN}' | cut -d ' ' -f 1)\" = '{proxy_sha}' ]; "
                "rm -f /data/.g3_sd_boot_disabled; "
                "sync; "
                "mount -o remount,ro /vendor 2>/dev/null || true; "
                "rm -rf /dev/g3-autoboot-stage; "
                "trap - EXIT; "
                "grep ' /vendor ' /proc/self/mountinfo"
            ),
            timeout=120,
        )
        print(out)
        print(
            "Card-present auto-boot installed!\n"
            "  - SD card inserted -> automatically boots SD OS after ~3s grace window\n"
            "  - Press or hold Back button once the stock wallpaper appears (~3s grace window) -> cancels & stays on stock\n"
            "  - Booted without the SD card (power off before removing/inserting; never hot-unplug in SD OS) -> stays on 100% stock Enforcing\n"
            "  - Persistent disable without uninstall: touch /data/.g3_sd_boot_disabled"
        )


def uninstall_autoboot(
    *,
    restore_hook: Path | None = None,
    adb: str = "adb",
    serial: str | None = None,
    transport: str | int | None = None,
) -> None:
    """Remove /vendor/g3_sd_boot and restore factory /vendor/lib64/gps.default.so (or a saved hook)."""
    base = adb_cmd(adb, serial, transport)
    verify_stock_session(base, require_permissive=True)

    cur_stock_sha = _remote_sha256(base, GPS_STOCK)
    if cur_stock_sha != STOCK_GPS_HAL_SHA256:
        raise RuntimeError(
            f"Refusing to uninstall: {GPS_STOCK} does not match factory hash {STOCK_GPS_HAL_SHA256} (got {cur_stock_sha})."
        )

    if restore_hook:
        hook_bytes = restore_hook.read_bytes()
        hook_sha = sha256(hook_bytes).hexdigest()
        adb_checked(base, "push", str(restore_hook), "/dev/g3-restore-hook", timeout=20)
        adb_shell_text(
            base,
            (
                "set -eu; "
                f"[ \"$(sha256sum /dev/g3-restore-hook | cut -d ' ' -f 1)\" = '{hook_sha}' ]; "
                "mount -o remount,rw /vendor; "
                "trap 'mount -o remount,ro /vendor; rm -f /dev/g3-restore-hook' EXIT; "
                f"cp /dev/g3-restore-hook '{GPS_MAIN}.tmp'; "
                f"chmod 0644 '{GPS_MAIN}.tmp'; chown root:root '{GPS_MAIN}.tmp'; "
                f"chcon u:object_r:vendor_file:s0 '{GPS_MAIN}.tmp' 2>/dev/null || true; "
                f"mv -f '{GPS_MAIN}.tmp' '{GPS_MAIN}'; "
                f"[ \"$(sha256sum '{GPS_MAIN}' | cut -d ' ' -f 1)\" = '{hook_sha}' ]; "
                f"rm -rf '{AUTOBOOT_DIR}' '{PAYLOAD_DIR}'; "
                "sync; mount -o remount,ro /vendor 2>/dev/null || true; rm -f /dev/g3-restore-hook; trap - EXIT"
            ),
            timeout=30,
        )
        print(f"Removed {AUTOBOOT_DIR} and restored saved hook ({hook_sha[:16]}...); /vendor remounted ro.")
    else:
        adb_shell_text(
            base,
            (
                "set -eu; "
                "mount -o remount,rw /vendor; "
                "trap 'mount -o remount,ro /vendor' EXIT; "
                f"cp '{GPS_STOCK}' '{GPS_MAIN}.tmp'; "
                f"chmod 0644 '{GPS_MAIN}.tmp'; chown root:root '{GPS_MAIN}.tmp'; "
                f"chcon u:object_r:vendor_file:s0 '{GPS_MAIN}.tmp' 2>/dev/null || true; "
                f"mv -f '{GPS_MAIN}.tmp' '{GPS_MAIN}'; "
                f"[ \"$(sha256sum '{GPS_MAIN}' | cut -d ' ' -f 1)\" = '{STOCK_GPS_HAL_SHA256}' ]; "
                f"rm -f '{GPS_STOCK}'; "
                f"rm -rf '{AUTOBOOT_DIR}' '{PAYLOAD_DIR}'; "
                "sync; mount -o remount,ro /vendor 2>/dev/null || true; trap - EXIT"
            ),
            timeout=30,
        )
        print(f"Removed {AUTOBOOT_DIR} and restored factory {GPS_MAIN} ({STOCK_GPS_HAL_SHA256[:16]}...); /vendor remounted ro.")
