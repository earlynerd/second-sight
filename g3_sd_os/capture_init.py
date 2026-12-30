"""One-shot pre-free 576 KiB kernel .init capture for DJI Goggles 3 builds 35808/38460.

On supported retail builds, start_dji_system.sh executes:
    rm -rf /data/remote_cache
    ...
    cat /proc/deferred_initcalls &   # triggers free_initmem() in ~300 ms
    ...
    insmod icc.ko                    # required before stock dji_sys turns USB on

Because USB does not enumerate until after icc.ko loads (which is after
free_initmem() has already wiped physical 0xEE0000..0xF6FFFF), capture runs
on-device inside an early-boot one-shot helper compiled locally from clean-room
C by Zig (zero DJI IP, zero kernel memory writes, SELinux stays Enforcing):

  1. Verifies the detected stock build profile, battery level, /vendor/build.prop, and
     /vendor/lib64/gps.default.so. Saves local backups + capture_restore.json.
  2. Auto-detects the /vendor GPS hook state:
     - Bone-stock goggles (public default, gps.default.so == 57a7043d...):
       Copies factory gps.default.so -> /vendor/lib64/gps.default.stock.so FIRST
       and verifies its hash before atomically installing the temporary clean-room
       passthrough proxy at /vendor/lib64/gps.default.so + static worker at
       /vendor/lib64/g3_initcap/capture.
     - Existing Natartos boot-hook unit (gps.default.stock.so == 57a7043d...,
       gps.default.so == 64766260..., boot-supervisor present):
       Leaves gps.default.so and gps.default.stock.so untouched; temporarily
       swaps only /vendor/lib64/natartos_boot/boot-supervisor with the static
       worker and restores it byte-exact afterward.
  3. Plants a self-cleaning hardlink pad (~350k entries) in /data/remote_cache
     to delay free_initmem() to ~20s, ensures `dji.system_service=1` is in
     /vendor/build.prop, arms /blackbox/g3_initcap.arm, and reboots via
     `busybox reboot -f`.
  4. At ~4s uptime (well before free_initmem()), the worker reads 576 KiB from
     /dev/mem (O_RDONLY) -> /blackbox/g3_initcap.bin, removes the arm file, and
     writes `1` to /sys/class/typec_usb_0/typec_usb/otg_state once g1/UDC binds
     so USB enumerates cleanly without needing a power cycle.
  5. Host enables ADB via Toolya, pulls /blackbox/g3_initcap.bin + log, verifies
     .init.text SHA-256, cleans /blackbox/g3_initcap.*, and restores all /vendor
     files byte-exact (remounting /vendor read-only).

IMPORTANT: Power off any aircraft during the capture reboot.
"""

from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time

from .adb_watch import find_toolya, probe_usb, run_toolya_adb
from .constants import (
    G3_PRODUCT,
    INIT_SIZE,
    INIT_TEXT_SIZE,
    NATARTOS_GPS_PROXY_SHA256,
    STOCK_GPS_HAL_SHA256,
)
from .extract import (
    AmbiguousAdbTargetError,
    adb_checked,
    adb_cmd,
    adb_shell_text,
    find_target_transport,
    verify_stock_session,
)
from .zig_tools import compile_gps_proxy_aarch64, compile_static_aarch64


_REMOUNT_HELPER = (
    "remount_vendor_ro() { "
    "if mount -o remount,ro /vendor 2>/dev/null; then return 0; fi; "
    "if [ \"$(getprop init.svc.dji_sys 2>/dev/null || true)\" = running ]; then "
    "setprop ctl.stop dji_sys 2>/dev/null || true; fi; "
    "remount_rc=1; "
    "for _t in 1 2 3 4 5; do sleep 1; "
    "if mount -o remount,ro /vendor 2>/dev/null; then remount_rc=0; break; fi; done; "
    "if [ \"$remount_rc\" != 0 ]; then mount -o remount,ro /vendor; fi; }; "
    "remount_vendor_ro_restore() { remount_stopped_dji_sys=0; remount_rc=0; "
    "if ! mount -o remount,ro /vendor 2>/dev/null; then "
    "if [ \"$(getprop init.svc.dji_sys 2>/dev/null || true)\" = running ]; then "
    "setprop ctl.stop dji_sys 2>/dev/null || true; remount_stopped_dji_sys=1; fi; "
    "remount_rc=1; "
    "for _t in 1 2 3 4 5; do sleep 1; "
    "if mount -o remount,ro /vendor 2>/dev/null; then remount_rc=0; break; fi; done; "
    "if [ \"$remount_rc\" != 0 ]; then mount -o remount,ro /vendor || remount_rc=$?; fi; fi; "
    "if [ \"$remount_stopped_dji_sys\" = 1 ]; then setprop ctl.start dji_sys 2>/dev/null || true; fi; "
    "return \"$remount_rc\"; }; "
)


C_DIR = Path(__file__).with_name("c")
MIN_BATTERY_PCT = 25
ARM_TOKEN = "g3-initcap-v1\n"

GPS_MAIN = "/vendor/lib64/gps.default.so"
GPS_STOCK = "/vendor/lib64/gps.default.stock.so"
NATARTOS_SUPERVISOR = "/vendor/lib64/natartos_boot/boot-supervisor"
WORKER_DIR = "/vendor/lib64/g3_initcap"
WORKER_BIN = "/vendor/lib64/g3_initcap/capture"


def _run_toolya_permissive(toolya: Path, timeout: float = 30.0) -> None:
    env = {**os.environ, "NATARTOS_ADB_HOST": "127.0.0.1:5037"}
    res = subprocess.run(
        [str(toolya), "selinux", "permissive", "--yes"],
        capture_output=True, text=True, timeout=timeout, env=env, encoding="utf-8", errors="replace",
    )
    if res.returncode != 0:
        detail = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
        raise RuntimeError(f"toolya selinux permissive failed: {detail}")


def _remote_sha256(base: list[str], path: str) -> str | None:
    out = adb_shell_text(
        base,
        f"if [ -f '{path}' ]; then sha256sum '{path}' | cut -d ' ' -f 1; else echo MISSING; fi",
    )
    return None if out == "MISSING" else out.strip().lower()


def _detect_vendor_mode(base: list[str]) -> tuple[str, str | None, str | None]:
    """Return (mode, gps_sha, stock_sha) after fail-closed verification."""
    gps_sha = _remote_sha256(base, GPS_MAIN)
    stock_sha = _remote_sha256(base, GPS_STOCK)
    sup_sha = _remote_sha256(base, NATARTOS_SUPERVISOR)

    if gps_sha == STOCK_GPS_HAL_SHA256:
        if stock_sha is not None and stock_sha != STOCK_GPS_HAL_SHA256:
            raise RuntimeError(
                f"Unexpected {GPS_STOCK} hash ({stock_sha}); refusing to touch /vendor/lib64."
            )
        return "stock_proxy", gps_sha, stock_sha

    if gps_sha == NATARTOS_GPS_PROXY_SHA256 and stock_sha == STOCK_GPS_HAL_SHA256 and sup_sha is not None:
        return "natartos_supervisor", gps_sha, stock_sha

    raise RuntimeError(
        f"Unsupported /vendor/lib64 GPS hook state: "
        f"gps.default.so={gps_sha}, gps.default.stock.so={stock_sha}, boot-supervisor={sup_sha}. "
        f"Expected bone-stock ({STOCK_GPS_HAL_SHA256[:12]}...) or Natartos boot hook ({NATARTOS_GPS_PROXY_SHA256[:12]}...)."
    )


def restore_build_prop(
    backup_path: Path,
    *,
    adb: str = "adb",
    serial: str | None = None,
    transport: str | int | None = None,
) -> None:
    """Restore byte-exact /vendor files from capture_restore.json OR a standalone build.prop backup."""
    if backup_path.suffix == ".json":
        manifest = json.loads(backup_path.read_text(encoding="utf-8"))
        _restore_from_manifest(manifest, adb=adb, serial=serial, transport=transport)
        return

    orig_bytes = backup_path.read_bytes()
    orig_sha = sha256(orig_bytes).hexdigest()
    base = adb_cmd(adb, serial, transport)
    adb_checked(base, "push", str(backup_path), "/dev/g3-build-prop.bak", timeout=20)
    adb_shell_text(
        base,
        (
            "set -eu; " + _REMOUNT_HELPER +
            f"[ \"$(sha256sum /dev/g3-build-prop.bak | cut -d ' ' -f 1)\" = '{orig_sha}' ]; "
            "mount -o remount,rw /vendor; "
            "trap 'remount_vendor_ro_restore; rm -f /dev/g3-build-prop.bak' EXIT; "
            "cat /dev/g3-build-prop.bak > /vendor/build.prop; "
            "sync; "
            f"[ \"$(sha256sum /vendor/build.prop | cut -d ' ' -f 1)\" = '{orig_sha}' ]; "
            "remount_vendor_ro_restore; "
            "rm -f /dev/g3-build-prop.bak; "
            "trap - EXIT; "
            "grep ' /vendor ' /proc/self/mountinfo"
        ),
        timeout=30,
    )
    print(f"Restored pre-capture /vendor/build.prop ({orig_sha[:16]}...) and remounted /vendor ro.")


def _restore_from_manifest(
    manifest: dict,
    *,
    adb: str = "adb",
    serial: str | None = None,
    transport: str | int | None = None,
) -> None:
    """Atomically restore all /vendor files modified for capture and remount /vendor ro."""
    base = adb_cmd(adb, serial, transport)
    mode = manifest["mode"]
    bp_backup = Path(manifest["build_prop_backup"])
    bp_sha = manifest["build_prop_sha256"]
    if sha256(bp_backup.read_bytes()).hexdigest() != bp_sha:
        raise RuntimeError(f"Local build.prop backup hash mismatch: {bp_backup}")

    adb_checked(base, "push", str(bp_backup), "/dev/g3-restore-bp", timeout=20)

    if mode == "stock_proxy":
        gps_backup = Path(manifest["gps_backup"])
        gps_sha = manifest["gps_sha256"]
        if gps_sha != STOCK_GPS_HAL_SHA256 or sha256(gps_backup.read_bytes()).hexdigest() != STOCK_GPS_HAL_SHA256:
            raise RuntimeError(f"Local factory GPS HAL backup hash mismatch: {gps_backup}")
        remove_stock_copy = not manifest.get("had_gps_stock_copy", False)
        adb_checked(base, "push", str(gps_backup), "/dev/g3-restore-gps", timeout=20)
        rm_extra = f"rm -f '{GPS_STOCK}'; " if remove_stock_copy else ""
        adb_shell_text(
            base,
            (
                "set -eu; " + _REMOUNT_HELPER +
                f"[ \"$(sha256sum /dev/g3-restore-bp | cut -d ' ' -f 1)\" = '{bp_sha}' ]; "
                f"[ \"$(sha256sum /dev/g3-restore-gps | cut -d ' ' -f 1)\" = '{gps_sha}' ]; "
                "mount -o remount,rw /vendor; "
                "trap 'remount_vendor_ro_restore; rm -f /dev/g3-restore-bp /dev/g3-restore-gps' EXIT; "
                f"cp /dev/g3-restore-gps '{GPS_MAIN}.restore.tmp'; "
                f"chmod 0644 '{GPS_MAIN}.restore.tmp'; "
                f"chown root:root '{GPS_MAIN}.restore.tmp'; "
                f"chcon u:object_r:vendor_file:s0 '{GPS_MAIN}.restore.tmp' 2>/dev/null || true; "
                f"mv -f '{GPS_MAIN}.restore.tmp' '{GPS_MAIN}'; "
                f"[ \"$(sha256sum '{GPS_MAIN}' | cut -d ' ' -f 1)\" = '{gps_sha}' ]; "
                f"rm -rf '{WORKER_DIR}'; "
                f"{rm_extra}"
                "cat /dev/g3-restore-bp > /vendor/build.prop; "
                "sync; "
                f"[ \"$(sha256sum /vendor/build.prop | cut -d ' ' -f 1)\" = '{bp_sha}' ]; "
                "remount_vendor_ro_restore; "
                "rm -f /dev/g3-restore-bp /dev/g3-restore-gps; "
                "trap - EXIT"
            ),
            timeout=30,
        )
        print(
            f"Restored factory {GPS_MAIN} ({gps_sha[:16]}...) and /vendor/build.prop ({bp_sha[:16]}...); "
            "/vendor remounted ro."
        )
    elif mode == "natartos_supervisor":
        sup_backup = Path(manifest["supervisor_backup"])
        sup_sha = manifest["supervisor_sha256"]
        if sha256(sup_backup.read_bytes()).hexdigest() != sup_sha:
            raise RuntimeError(f"Local boot-supervisor backup hash mismatch: {sup_backup}")
        adb_checked(base, "push", str(sup_backup), "/dev/g3-restore-sup", timeout=30)
        adb_shell_text(
            base,
            (
                "set -eu; " + _REMOUNT_HELPER +
                f"[ \"$(sha256sum /dev/g3-restore-bp | cut -d ' ' -f 1)\" = '{bp_sha}' ]; "
                f"[ \"$(sha256sum /dev/g3-restore-sup | cut -d ' ' -f 1)\" = '{sup_sha}' ]; "
                "mount -o remount,rw /vendor; "
                "trap 'remount_vendor_ro_restore; rm -f /dev/g3-restore-bp /dev/g3-restore-sup' EXIT; "
                f"cp /dev/g3-restore-sup '{NATARTOS_SUPERVISOR}.restore.tmp'; "
                f"chmod 0755 '{NATARTOS_SUPERVISOR}.restore.tmp'; "
                f"chown root:root '{NATARTOS_SUPERVISOR}.restore.tmp'; "
                f"chcon u:object_r:vendor_file:s0 '{NATARTOS_SUPERVISOR}.restore.tmp' 2>/dev/null || true; "
                f"mv -f '{NATARTOS_SUPERVISOR}.restore.tmp' '{NATARTOS_SUPERVISOR}'; "
                f"[ \"$(sha256sum '{NATARTOS_SUPERVISOR}' | cut -d ' ' -f 1)\" = '{sup_sha}' ]; "
                "cat /dev/g3-restore-bp > /vendor/build.prop; "
                "sync; "
                f"[ \"$(sha256sum /vendor/build.prop | cut -d ' ' -f 1)\" = '{bp_sha}' ]; "
                "remount_vendor_ro_restore; "
                "rm -f /dev/g3-restore-bp /dev/g3-restore-sup; "
                "trap - EXIT"
            ),
            timeout=30,
        )
        print(
            f"Restored {NATARTOS_SUPERVISOR} ({sup_sha[:16]}...) and /vendor/build.prop ({bp_sha[:16]}...); "
            "/vendor remounted ro."
        )
    else:
        raise RuntimeError(f"Unknown restore mode: {mode!r}")


def _stage_hardlink_pad(base: list[str], zig: Path, dirs: int, links_per_dir: int) -> int:
    """Compile padtool statically and populate /data/remote_cache with hardlink entries."""
    with TemporaryDirectory() as tmp:
        padtool = Path(tmp) / "padtool"
        compile_static_aarch64(zig, C_DIR / "padtool.c", padtool)
        adb_shell_text(base, "mkdir -p /dev/g3-initcap && chmod 0700 /dev/g3-initcap")
        adb_checked(base, "push", str(padtool), "/dev/g3-initcap/padtool", timeout=30)
        adb_shell_text(base, "chmod 0700 /dev/g3-initcap/padtool")

    print(f"Staging hardlink pad in /data/remote_cache ({dirs} dirs x {links_per_dir} links) ...", flush=True)
    out = adb_shell_text(
        base,
        (
            "set -eu; "
            "rm -rf /data/remote_cache; "
            "mkdir -p /data/remote_cache; "
            f"i=0; while [ $i -lt {dirs} ]; do "
            "  d=/data/remote_cache/d$i; mkdir -p \"$d\"; : > \"$d/f0\"; i=$((i + 1)); "
            "done; "
            f"/dev/g3-initcap/padtool link /data/remote_cache {links_per_dir}; "
            "rm -rf /dev/g3-initcap; "
            "sync"
        ),
        timeout=180,
    )
    print(f"  {out}", flush=True)
    match = re.search(r"links=(\d+)", out)
    if not match:
        raise RuntimeError(f"Unexpected padtool output: {out}")
    return int(match.group(1))


def capture_init_region(
    output_dir: Path,
    *,
    zig: Path,
    toolya: Path | None = None,
    adb: str = "adb",
    serial: str | None = None,
    transport: str | int | None = None,
    target_product: str = G3_PRODUCT,
    pad_dirs: int = 200,
    links_per_dir: int = 2200,
    boot_timeout: float = 90.0,
    dry_run: bool = False,
) -> Path:
    """Perform the one-shot pre-free 576 KiB .init capture and restore /vendor byte-exact."""
    toolya_exe = find_toolya(toolya)
    base = adb_cmd(adb, serial, transport)
    session = verify_stock_session(base, require_permissive=False)
    profile = session["profile"]
    pre_boot_id = session["boot_id"]
    output_dir.mkdir(parents=True, exist_ok=True)

    # Check battery level if exposed by sysfs
    cap_txt = adb_shell_text(base, "cat /sys/class/power_supply/*/capacity 2>/dev/null | head -n 1 || echo -1")
    try:
        battery = int(cap_txt)
    except ValueError:
        battery = -1
    if 0 <= battery < MIN_BATTERY_PCT:
        raise RuntimeError(f"Battery too low ({battery}%); charge to at least {MIN_BATTERY_PCT}% before capture reboot")

    # Verify /vendor/build.prop (bone-stock or stock + dji.system_service=1)
    stock_bp = adb_checked(base, "exec-out", "cat /vendor/build.prop", timeout=15)
    bp_sha = sha256(stock_bp).hexdigest()
    existing_lines = {line.strip() for line in stock_bp.decode("utf-8", errors="replace").splitlines()}
    expected_bp = profile.stock_vendor_build_prop_sha256
    if bp_sha != expected_bp:
        stripped = b"\n".join(
            line for line in stock_bp.splitlines() if line.strip() != b"dji.system_service=1"
        ) + b"\n"
        if sha256(stripped).hexdigest() != expected_bp:
            raise RuntimeError(
                f"/vendor/build.prop does not match stock build {profile.build_incremental} "
                f"(got {bp_sha}, expected {expected_bp}). "
                "Restore stock /vendor/build.prop before running capture-init."
            )

    mode, gps_sha, stock_gps_sha = _detect_vendor_mode(base)
    bp_backup = output_dir / "vendor_build.prop.stock.bak"
    bp_backup.write_bytes(stock_bp)

    need_sys_line = "dji.system_service=1" not in existing_lines
    total_est = pad_dirs * links_per_dir

    # Always compile & ELF-verify the clean-room capture artifacts locally (even on dry-run)
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        worker_path = work / "g3_initcap_worker"
        worker_bytes = compile_static_aarch64(zig, C_DIR / "initcap_worker.c", worker_path)
        worker_sha = sha256(worker_bytes).hexdigest()
        proxy_bytes: bytes | None = None
        proxy_sha: str | None = None
        if mode == "stock_proxy":
            proxy_path = work / "gps.default.so"
            proxy_bytes = compile_gps_proxy_aarch64(zig, C_DIR / "initcap_proxy.c", proxy_path)
            proxy_sha = sha256(proxy_bytes).hexdigest()

        print(
            f"Preflight OK: mode={mode}, build.prop={bp_sha[:16]}..., "
            f"worker={worker_sha[:12]}... ({len(worker_bytes):,} B)"
            + (f", proxy={proxy_sha[:12]}... ({len(proxy_bytes):,} B)" if proxy_bytes else ""),
            flush=True,
        )

        if dry_run:
            bp_note = "append 'dji.system_service=1'" if need_sys_line else "keep existing 'dji.system_service=1'"
            print(
                f"[dry-run] Would back up /vendor ({mode}), stage {total_est:,} hardlink entries in "
                f"/data/remote_cache, {bp_note} in /vendor/build.prop, arm /blackbox/g3_initcap.arm, "
                "reboot via busybox reboot -f, wake USB, pull & verify /blackbox/g3_initcap.bin, "
                "and restore /vendor byte-exact."
            )
            return output_dir / "kernel_init.bin"

        # Save local backups + restore manifest BEFORE touching /vendor
        restore_manifest: dict = {
            "mode": mode,
            "build_prop_backup": str(bp_backup.resolve()),
            "build_prop_sha256": bp_sha,
        }
        if mode == "stock_proxy":
            gps_backup = output_dir / "gps.default.stock.so.bak"
            gps_data = adb_checked(base, "exec-out", f"cat '{GPS_MAIN}'", timeout=20)
            if sha256(gps_data).hexdigest() != STOCK_GPS_HAL_SHA256:
                raise RuntimeError("Pulled factory GPS HAL failed SHA-256 verification")
            gps_backup.write_bytes(gps_data)
            restore_manifest["gps_backup"] = str(gps_backup.resolve())
            restore_manifest["gps_sha256"] = STOCK_GPS_HAL_SHA256
            restore_manifest["had_gps_stock_copy"] = stock_gps_sha == STOCK_GPS_HAL_SHA256
        else:
            sup_backup = output_dir / "boot-supervisor.bak"
            sup_data = adb_checked(base, "exec-out", f"cat '{NATARTOS_SUPERVISOR}'", timeout=30)
            sup_sha = sha256(sup_data).hexdigest()
            sup_backup.write_bytes(sup_data)
            restore_manifest["supervisor_backup"] = str(sup_backup.resolve())
            restore_manifest["supervisor_sha256"] = sup_sha

        restore_path = output_dir / "capture_restore.json"
        restore_path.write_text(json.dumps(restore_manifest, indent=2) + "\n", encoding="utf-8")
        print(f"Saved restore manifest -> {restore_path}", flush=True)

        # Stage hardlink pad first (safe, lives only in /data/remote_cache)
        created_links = _stage_hardlink_pad(base, zig, pad_dirs, links_per_dir)

        # Stage temporary /vendor capture artifacts atomically with hash verification
        patched_bp = stock_bp.rstrip(b"\n") + b"\ndji.system_service=1\n" if need_sys_line else stock_bp
        patched_bp_sha = sha256(patched_bp).hexdigest()
        bp_tmp = work / "build.prop.cap"
        bp_tmp.write_bytes(patched_bp)

        adb_checked(base, "push", str(bp_tmp), "/dev/g3-cap-bp", timeout=20)
        adb_checked(base, "push", str(worker_path), "/dev/g3-cap-worker", timeout=30)

        if mode == "stock_proxy":
            assert proxy_sha is not None
            adb_checked(base, "push", str(work / "gps.default.so"), "/dev/g3-cap-proxy", timeout=20)
            # CRITICAL SAFETY INVARIANT: verify /vendor/lib64/gps.default.stock.so == factory hash
            # and sync BEFORE replacing /vendor/lib64/gps.default.so!
            adb_shell_text(
                base,
                (
                    "set -eu; " + _REMOUNT_HELPER +
                    f"[ \"$(sha256sum /dev/g3-cap-bp | cut -d ' ' -f 1)\" = '{patched_bp_sha}' ]; "
                    f"[ \"$(sha256sum /dev/g3-cap-worker | cut -d ' ' -f 1)\" = '{worker_sha}' ]; "
                    f"[ \"$(sha256sum /dev/g3-cap-proxy | cut -d ' ' -f 1)\" = '{proxy_sha}' ]; "
                    "mount -o remount,rw /vendor; "
                    "trap 'remount_vendor_ro_restore; rm -f /dev/g3-cap-bp /dev/g3-cap-worker /dev/g3-cap-proxy' EXIT; "
                    f"if [ ! -f '{GPS_STOCK}' ]; then "
                    f"  cp '{GPS_MAIN}' '{GPS_STOCK}.tmp'; "
                    f"  chmod 0644 '{GPS_STOCK}.tmp'; chown root:root '{GPS_STOCK}.tmp'; "
                    f"  chcon u:object_r:vendor_file:s0 '{GPS_STOCK}.tmp' 2>/dev/null || true; "
                    f"  mv -f '{GPS_STOCK}.tmp' '{GPS_STOCK}'; "
                    "  sync; "
                    "fi; "
                    f"[ \"$(sha256sum '{GPS_STOCK}' | cut -d ' ' -f 1)\" = '{STOCK_GPS_HAL_SHA256}' ]; "
                    f"mkdir -p '{WORKER_DIR}'; chmod 0755 '{WORKER_DIR}'; chown root:root '{WORKER_DIR}'; "
                    f"chcon u:object_r:vendor_file:s0 '{WORKER_DIR}' 2>/dev/null || true; "
                    f"cp /dev/g3-cap-worker '{WORKER_BIN}.tmp'; "
                    f"chmod 0755 '{WORKER_BIN}.tmp'; chown root:root '{WORKER_BIN}.tmp'; "
                    f"chcon u:object_r:vendor_file:s0 '{WORKER_BIN}.tmp' 2>/dev/null || true; "
                    f"mv -f '{WORKER_BIN}.tmp' '{WORKER_BIN}'; "
                    f"[ \"$(sha256sum '{WORKER_BIN}' | cut -d ' ' -f 1)\" = '{worker_sha}' ]; "
                    f"cp /dev/g3-cap-proxy '{GPS_MAIN}.tmp'; "
                    f"chmod 0644 '{GPS_MAIN}.tmp'; chown root:root '{GPS_MAIN}.tmp'; "
                    f"chcon u:object_r:vendor_file:s0 '{GPS_MAIN}.tmp' 2>/dev/null || true; "
                    f"mv -f '{GPS_MAIN}.tmp' '{GPS_MAIN}'; "
                    f"[ \"$(sha256sum '{GPS_MAIN}' | cut -d ' ' -f 1)\" = '{proxy_sha}' ]; "
                    "cat /dev/g3-cap-bp > /vendor/build.prop; "
                    "sync; "
                    f"[ \"$(sha256sum /vendor/build.prop | cut -d ' ' -f 1)\" = '{patched_bp_sha}' ]; "
                    "remount_vendor_ro; "
                    "rm -f /dev/g3-cap-bp /dev/g3-cap-worker /dev/g3-cap-proxy; "
                    "trap - EXIT"
                ),
                timeout=30,
            )
        else:
            adb_shell_text(
                base,
                (
                    "set -eu; " + _REMOUNT_HELPER +
                    f"[ \"$(sha256sum /dev/g3-cap-bp | cut -d ' ' -f 1)\" = '{patched_bp_sha}' ]; "
                    f"[ \"$(sha256sum /dev/g3-cap-worker | cut -d ' ' -f 1)\" = '{worker_sha}' ]; "
                    "mount -o remount,rw /vendor; "
                    "trap 'remount_vendor_ro_restore; rm -f /dev/g3-cap-bp /dev/g3-cap-worker' EXIT; "
                    f"cp /dev/g3-cap-worker '{NATARTOS_SUPERVISOR}.tmp'; "
                    f"chmod 0755 '{NATARTOS_SUPERVISOR}.tmp'; chown root:root '{NATARTOS_SUPERVISOR}.tmp'; "
                    f"chcon u:object_r:vendor_file:s0 '{NATARTOS_SUPERVISOR}.tmp' 2>/dev/null || true; "
                    f"mv -f '{NATARTOS_SUPERVISOR}.tmp' '{NATARTOS_SUPERVISOR}'; "
                    f"[ \"$(sha256sum '{NATARTOS_SUPERVISOR}' | cut -d ' ' -f 1)\" = '{worker_sha}' ]; "
                    "cat /dev/g3-cap-bp > /vendor/build.prop; "
                    "sync; "
                    f"[ \"$(sha256sum /vendor/build.prop | cut -d ' ' -f 1)\" = '{patched_bp_sha}' ]; "
                    "remount_vendor_ro; "
                    "rm -f /dev/g3-cap-bp /dev/g3-cap-worker; "
                    "trap - EXIT"
                ),
                timeout=30,
            )

        # Arm one-shot capture token and clear any stale output files
        adb_shell_text(
            base,
            (
                "set -eu; "
                "rm -f /blackbox/g3_initcap.bin /blackbox/g3_initcap.bin.tmp /blackbox/g3_initcap.log /blackbox/g3_initcap.arm; "
                f"printf '{ARM_TOKEN}' > /blackbox/g3_initcap.arm; "
                "chmod 0600 /blackbox/g3_initcap.arm; "
                "chown root:root /blackbox/g3_initcap.arm; "
                "sync"
            ),
            timeout=20,
        )

    print("Armed /blackbox/g3_initcap.arm; triggering capture reboot ...", flush=True)
    subprocess.run([*base, "shell", "-T", "sync && /system/xbin/busybox reboot -f"], timeout=20)
    time.sleep(4.0)

    # Wait for the target goggles' ADB transport (product-filtered, safe when another
    # device with the same adb serial is also attached) and enable ADB via Toolya.
    t_reboot = time.monotonic()
    deadline = t_reboot + boot_timeout
    print(f"Waiting for {target_product} ADB on USB (timeout {boot_timeout:.0f}s) ...", flush=True)
    new_transport: str | None = None
    last_enable = 0.0
    while time.monotonic() < deadline:
        try:
            new_transport = find_target_transport(adb, target_product)
        except AmbiguousAdbTargetError:
            raise
        except (subprocess.SubprocessError, OSError, RuntimeError):
            new_transport = None
        if new_transport:
            print(
                f"  [{time.monotonic() - t_reboot:.1f}s] ADB transport {new_transport} "
                f"({target_product}) online",
                flush=True,
            )
            break
        if time.monotonic() - last_enable >= 1.5:
            try:
                present, adb_live, ignored, _ = probe_usb()
            except NotImplementedError:
                present, adb_live, ignored = True, False, False
            if present and not ignored:
                print(
                    f"  [{time.monotonic() - t_reboot:.1f}s] Goggles on USB; enabling ADB via Toolya ...",
                    flush=True,
                )
                run_toolya_adb(toolya_exe, telemetry=False, timeout=20.0)
            last_enable = time.monotonic()
        time.sleep(0.5)

    if not new_transport:
        raise RuntimeError(
            "Goggles did not re-enumerate on USB within timeout. Power-cycle if needed, enable ADB "
            f"with Toolya, and run `second-sight capture-init --restore-only {restore_path}`."
        )

    print(
        f"  [{time.monotonic() - t_reboot:.1f}s] setting SELinux permissive & pulling capture ...",
        flush=True,
    )
    new_base = adb_cmd(adb, transport=new_transport)

    new_boot_id = ""
    payload = b""
    cap_log = ""
    dmesg_witnesses: list[str] = []
    init_path = output_dir / "kernel_init.bin"
    permissive_exc: Exception | None = None
    try:
        try:
            _run_toolya_permissive(toolya_exe)
        except Exception as exc:
            permissive_exc = exc
            raise
        new_boot_id = adb_shell_text(new_base, "cat /proc/sys/kernel/random/boot_id")
        cap_log = adb_shell_text(new_base, "cat /blackbox/g3_initcap.log 2>/dev/null || echo '(no log)'")
        dmesg_txt = adb_shell_text(
            new_base,
            "dmesg 2>/dev/null | grep -E 'G3_INITCAP|Running do_deferred_initcalls\\(\\)|Freeing unused kernel memory: 576K' || :",
        )
        dmesg_witnesses = [line for line in dmesg_txt.splitlines() if line.strip()]
        payload = adb_checked(new_base, "exec-out", "cat /blackbox/g3_initcap.bin", timeout=30)
        if len(payload) == INIT_SIZE:
            init_path.write_bytes(payload)
        adb_shell_text(
            new_base,
            "rm -f /blackbox/g3_initcap.arm /blackbox/g3_initcap.bin /blackbox/g3_initcap.bin.tmp /blackbox/g3_initcap.log && sync",
            timeout=20,
        )
    finally:
        # ALWAYS restore /vendor files byte-exact and remount /vendor ro,
        # without masking a Toolya permissive failure if SELinux stayed Enforcing.
        try:
            _restore_from_manifest(restore_manifest, adb=adb, transport=new_transport)
        except Exception:
            if permissive_exc is None:
                raise

    if new_boot_id == pre_boot_id:
        raise RuntimeError("boot_id did not change after reboot")
    if len(payload) != INIT_SIZE:
        raise RuntimeError(
            f"Expected {INIT_SIZE} bytes in /blackbox/g3_initcap.bin, got {len(payload)}. "
            f"Worker log: {cap_log}"
        )

    init_text_sha = sha256(payload[:INIT_TEXT_SIZE]).hexdigest()
    init_path.write_bytes(payload)
    meta = {
        "captured_utc": datetime.now(timezone.utc).isoformat(),
        "build": profile.build_incremental,
        "mode": mode,
        "boot_id": new_boot_id,
        "pad_links": created_links,
        "bytes": len(payload),
        "sha256": sha256(payload).hexdigest(),
        "init_text_sha256": init_text_sha,
        "init_text_verified": init_text_sha == profile.init_text_sha256,
        "worker_log": cap_log.splitlines(),
        "dmesg_witnesses": dmesg_witnesses,
    }
    (output_dir / "kernel_init_manifest.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    if init_text_sha != profile.init_text_sha256:
        raise RuntimeError(
            f"Captured .init.text SHA-256 mismatch ({init_text_sha} != {profile.init_text_sha256}). "
            f"Worker log: {cap_log}; dmesg: {dmesg_witnesses}. "
            "Try increasing --links-per-dir so free_initmem() is delayed longer."
        )

    print(f"Worker log:\n  " + "\n  ".join(cap_log.splitlines()))
    print(f"SUCCESS: Verified 576 KiB pre-free .init saved -> {init_path}")
    return init_path
