"""Unified CLI for Second Sight."""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
from shlex import quote
import sys
from uuid import UUID, uuid4

from .adb_watch import DEFAULT_IGNORE, watch_loop
from .autoboot import install_autoboot, uninstall_autoboot
from .capture_init import capture_init_region, restore_build_prop
from .constants import KEXEC_MEM_MAX, KEXEC_MEM_MIN, STOCK_INIT_BIN_SHA256, SUPPORTED_BUILDS_DESC
from .extract import extract_stock_inputs
from .fdt import build_sd_dtb, extract_forwarded_bootargs
from .initramfs import PROFILE_NAME, build_initramfs
from .kernel_build import build_kernel_image
from .launcher import build_launcher_package
from .provision import detect_sd_card, format_sd_card, install_launcher, provision_sd_card
from .zig_tools import find_zig


def _cmd_watch_adb(args: argparse.Namespace) -> int:
    return watch_loop(
        args.toolya,
        interval=args.interval,
        settle=args.settle,
        enable_timeout=args.enable_timeout,
        toolya_timeout=args.toolya_timeout,
        cooldown_initial=args.cooldown,
        cooldown_max=args.cooldown_max,
        ignore_pat=args.ignore,
        telemetry=args.telemetry,
        once=args.once,
        dry_run=args.dry_run,
    )


def _cmd_extract(args: argparse.Namespace) -> int:
    extract_stock_inputs(args.out.resolve(), adb=args.adb, serial=args.serial, transport=args.transport)
    return 0


def _cmd_capture_init(args: argparse.Namespace) -> int:
    if args.restore_only:
        restore_build_prop(args.restore_only.resolve(), adb=args.adb, serial=args.serial, transport=args.transport)
        return 0
    zig = find_zig(args.zig)
    capture_init_region(
        args.out.resolve(),
        zig=zig,
        toolya=args.toolya,
        adb=args.adb,
        serial=args.serial,
        transport=args.transport,
        pad_dirs=args.pad_dirs,
        links_per_dir=args.links_per_dir,
        boot_timeout=args.boot_timeout,
        dry_run=args.dry_run,
    )
    return 0


def _cmd_build(args: argparse.Namespace) -> int:
    extracted = args.extracted.resolve()
    output = args.out.resolve()
    if output.exists():
        raise FileExistsError(f"Output directory already exists: {output}")

    zig = find_zig(args.zig)
    root_uuid = UUID(args.root_uuid)
    fixture_id = args.fixture_id or uuid4().hex
    attempt = args.attempt or uuid4().hex

    warm_kernel = (extracted / "kernel_dump_full.img").read_bytes()
    init_capture = (args.init_capture or (extracted / "kernel_init.bin")).resolve().read_bytes()
    stock_fdt = (extracted / "stock_live.dtb").read_bytes()

    forwarded = extract_forwarded_bootargs(stock_fdt)
    bootargs = " ".join([
        f"rdinit=/init maxcpus=4 kmemleak=off loglevel=8 initcall_debug g3_attempt={attempt}",
        "initcall_blacklist=kpanic_init,dji_minidump_init",
        "lsm=lockdown,yama,loadpin,safesetid,integrity,selinux enforcing=0",
        f"androidboot.selinux=permissive androidboot.init_rc=/{PROFILE_NAME}",
        "panic=3 splashboot=zv900 androidboot.hardware=e3t",
        *forwarded,
    ])

    print("1/3 Building clean-room kernel Image ...")
    image, symbols, kernel_rep = build_kernel_image(warm_kernel, init_capture, root_uuid, attempt, zig)
    profile = symbols.profile
    print(f"    Build:         {profile.build_incremental} ({profile.firmware_version})")
    print(f"    Image SHA-256: {kernel_rep['image_sha256']}")

    print("2/3 Patching stock FDT (disable eMMC, set SD bootargs) ...")
    dtb, dtb_rep = build_sd_dtb(stock_fdt, bootargs, profile=profile)
    print(f"    DTB SHA-256:   {dtb_rep['dtb_sha256']}")

    print("3/3 Generating SD init configs and packing rootfs.cpio.gz ...")
    cache_dir = args.cache_dir.resolve() if args.cache_dir else (output.parent / ".cache")
    rootfs, configs, initramfs_rep = build_initramfs(
        extracted,
        str(root_uuid),
        fixture_id,
        attempt,
        zig,
        args.alpine_initramfs.resolve() if args.alpine_initramfs else None,
        cache_dir,
        profile=profile,
        card_rc_sha256=args.card_rc_sha256,
        splash=args.splash,
    )
    print(f"    Splash:        {initramfs_rep['splash_source']} ({initramfs_rep['splash_sha256'][:16]}...)")
    if initramfs_rep["blackbox_config_sha256"]:
        print(f"    Blackbox cfg:  patched spc_manager type=0 ({initramfs_rep['blackbox_config_sha256'][:16]}...)")
    else:
        print("    Blackbox cfg:  skipped (re-run `second-sight extract` to pull stock blackbox.json)")
    print(f"    Initramfs:     {initramfs_rep['rootfs_sha256']} ({initramfs_rep['rootfs_bytes']:,} bytes)")

    output.mkdir(parents=True)
    payloads = {"Image": image, "retail-ram.dtb": dtb, "rootfs.cpio.gz": rootfs}
    for name, blob in {**payloads, **configs}.items():
        (output / name).write_bytes(blob)

    stage = f"/dev/g3-android-{attempt[:12]}"
    dry_load = (
        f"/system/bin/kexec -d -l {stage}/Image --dtb={stage}/retail-ram.dtb "
        f"--initrd={stage}/rootfs.cpio.gz {quote('--append=' + bootargs)} "
        f"--mem-min={KEXEC_MEM_MIN} --mem-max={KEXEC_MEM_MAX}"
    )

    manifest = {
        "scope": f"Base Goggles 3 build {profile.build_incremental} ({profile.firmware_version}) SD OS (stock UI, G3VIDEO DVR, root ADB)",
        "build": profile.build_incremental,
        "firmware_version": profile.firmware_version,
        "stock_release": profile.kernel_release,
        "attempt": attempt,
        "bootargs": bootargs,
        "ram_staging_dir": stage,
        "normal_slot_dry_load": dry_load,
        "load_window": {"start": KEXEC_MEM_MIN, "end_inclusive": KEXEC_MEM_MAX},
        "files": {
            name: {"bytes": len(blob), "sha256": sha256(blob).hexdigest()}
            for name, blob in payloads.items()
        },
        "kernel": kernel_rep,
        "dtb": dtb_rep,
        "initramfs": initramfs_rep,
        "sd_android": {
            "subtree": profile.subtree_path,
            "root_uuid": str(root_uuid),
            "fixture_id": fixture_id,
            "init_sha256": STOCK_INIT_BIN_SHA256,
            "rc_path": PROFILE_NAME,
            "rc_sha256": initramfs_rep["rc_sha256"],
            "fstab_sha256": initramfs_rep["fstab_sha256"],
            "early_mount_rc_sha256": initramfs_rep["early_mount_rc_sha256"],
        },
    }
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    if args.natartos:
        launcher_out = args.launcher_out.resolve() if args.launcher_out else (output / "natartos-launcher")
        print(f"Building Natartos launcher package -> {launcher_out} ...")
        build_launcher_package(output, launcher_out, args.natartos.resolve(), zig)

    print(f"Build complete -> {output}")
    return 0


def _cmd_detect_sd(args: argparse.Namespace) -> int:
    info = detect_sd_card(adb=args.adb, serial=args.serial, transport=args.transport)
    print(json.dumps(info, indent=2))
    return 0


def _cmd_format_sd(args: argparse.Namespace) -> int:
    info = format_sd_card(
        root_gib=args.root_gib,
        vendor_mib=args.vendor_mib,
        root_uuid=args.root_uuid,
        yes=args.yes,
        adb=args.adb,
        serial=args.serial,
        transport=args.transport,
    )
    print(json.dumps(info, indent=2))
    if "G3ROOT" in info:
        print(f"\nFormatted SD card ready! G3ROOT UUID: {info['G3ROOT']['uuid']}")
    return 0


def _cmd_provision_sd(args: argparse.Namespace) -> int:
    zig = find_zig(args.zig)
    provision_sd_card(args.bundle.resolve(), zig=zig, adb=args.adb, serial=args.serial, transport=args.transport)
    return 0


def _cmd_install_launcher(args: argparse.Namespace) -> int:
    install_launcher(args.launcher.resolve(), adb=args.adb, serial=args.serial, transport=args.transport)
    return 0


def _cmd_install_autoboot(args: argparse.Namespace) -> int:
    zig = find_zig(args.zig)
    install_autoboot(
        args.bundle.resolve(),
        zig=zig,
        replace_hook=args.replace_hook,
        backup_dir=args.backup_dir.resolve() if args.backup_dir else None,
        adb=args.adb,
        serial=args.serial,
        transport=args.transport,
    )
    return 0


def _cmd_uninstall_autoboot(args: argparse.Namespace) -> int:
    uninstall_autoboot(
        restore_hook=args.restore_hook.resolve() if args.restore_hook else None,
        adb=args.adb,
        serial=args.serial,
        transport=args.transport,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="second-sight",
        description=f"Second Sight — clean-room SD card OS builder for DJI Goggles 3 (builds {SUPPORTED_BUILDS_DESC}).",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    # watch-adb
    w = sub.add_parser("watch-adb", help="Watch USB and automatically enable ADB via Toolya after reboot.")
    w.add_argument("--toolya", type=Path, help="Path to toolya executable")
    w.add_argument("--interval", type=float, default=2.0)
    w.add_argument("--settle", type=float, default=4.0)
    w.add_argument("--enable-timeout", type=float, default=60.0)
    w.add_argument("--toolya-timeout", type=float, default=180.0)
    w.add_argument("--cooldown", type=float, default=15.0)
    w.add_argument("--cooldown-max", type=float, default=180.0)
    w.add_argument("--ignore", default=DEFAULT_IGNORE)
    w.add_argument("--telemetry", action="store_true")
    w.add_argument("--once", action="store_true")
    w.add_argument("--dry-run", action="store_true")
    w.set_defaults(func=_cmd_watch_adb)

    # extract
    ex = sub.add_parser("extract", help="Extract verified stock retail inputs from your goggles (read-only).")
    ex.add_argument("--out", type=Path, default=Path("extracted"), help="Output directory for extracted stock inputs")
    ex.add_argument("--adb", default="adb")
    ex.add_argument("--serial")
    ex.add_argument("--transport", help="Explicit adb transport id (selects one device when serials collide)")
    ex.set_defaults(func=_cmd_extract)

    # capture-init
    ci = sub.add_parser("capture-init", help="Capture 576 KiB pre-free .init via clean-room early-boot helper.")
    ci.add_argument("--out", type=Path, default=Path("extracted"), help="Directory to save kernel_init.bin and backups")
    ci.add_argument("--zig", type=Path, help="Path to Zig 0.15.2+ executable")
    ci.add_argument("--toolya", type=Path, help="Path to toolya executable")
    ci.add_argument("--adb", default="adb")
    ci.add_argument("--serial")
    ci.add_argument("--transport", help="Explicit adb transport id (selects one device when serials collide)")
    ci.add_argument("--pad-dirs", type=int, default=200)
    ci.add_argument("--links-per-dir", type=int, default=2200, help="Hardlinks per dir (200x2200 = 440k ~ 22s)")
    ci.add_argument("--boot-timeout", type=float, default=90.0)
    ci.add_argument("--dry-run", action="store_true")
    ci.add_argument("--restore-only", type=Path, help="Restore /vendor from capture_restore.json or build.prop backup")
    ci.set_defaults(func=_cmd_capture_init)

    # build
    b = sub.add_parser("build", help="Build the SD OS boot bundle (and optional Natartos launcher) 100%% offline.")
    b.add_argument("--extracted", type=Path, default=Path("extracted"), help="Directory created by `extract`")
    b.add_argument("--init-capture", type=Path, help="Path to 576 KiB kernel_init.bin (default: <extracted>/kernel_init.bin)")
    b.add_argument("--root-uuid", required=True, help="Filesystem UUID of the user's G3ROOT ext4 partition")
    b.add_argument("--fixture-id", help="Optional 32-hex fixture marker ID (generated if omitted)")
    b.add_argument("--attempt", help="Optional 32-hex attempt ID (generated if omitted)")
    b.add_argument("--card-rc-sha256", help="Override expected on-card sdsvc.x SHA-256 (for already-provisioned cards)")
    b.add_argument("--out", type=Path, default=Path("out/sd-os-bundle"), help="Output directory for built bundle")
    b.add_argument("--zig", type=Path, help="Path to Zig 0.15.2+ executable")
    b.add_argument("--alpine-initramfs", type=Path, help="Local Alpine AArch64 initramfs-virt (downloaded if omitted)")
    b.add_argument("--cache-dir", type=Path, help="Cache directory for upstream Alpine download")
    b.add_argument(
        "--splash",
        default="default",
        help="SD OS boot splash: 'default' (Second Sight logo), 'stock' (extracted /logo), or path to custom PNG/JPG/raw BGRA",
    )
    b.add_argument("--natartos", type=Path, help="Path to Natartos checkout (also builds Natartos launcher package)")
    b.add_argument("--launcher-out", type=Path, help="Output directory for Natartos launcher package")
    b.set_defaults(func=_cmd_build)

    # detect-sd
    ds = sub.add_parser("detect-sd", help="Inspect G3ROOT/G3VENDOR/G3VIDEO partitions on the inserted SD card.")
    ds.add_argument("--adb", default="adb")
    ds.add_argument("--serial")
    ds.add_argument("--transport", help="Explicit adb transport id (selects one device when serials collide)")
    ds.set_defaults(func=_cmd_detect_sd)

    # format-sd
    fs = sub.add_parser("format-sd", help="Partition and format a blank removable SD card inside the goggles.")
    fs.add_argument("--root-gib", type=int, default=6, help="Size of G3ROOT ext4 partition in GiB (default 6)")
    fs.add_argument("--vendor-mib", type=int, default=512, help="Size of G3VENDOR ext4 partition in MiB (default 512)")
    fs.add_argument("--root-uuid", help="Optional explicit UUID for G3ROOT (default: random)")
    fs.add_argument("--yes", action="store_true", help="Confirm erasing the removable SD card")
    fs.add_argument("--adb", default="adb")
    fs.add_argument("--serial")
    fs.add_argument("--transport", help="Explicit adb transport id (selects one device when serials collide)")
    fs.set_defaults(func=_cmd_format_sd)

    # provision-sd
    pr = sub.add_parser("provision-sd", help="Clone stock filesystems onto G3ROOT/G3VENDOR and deploy SD configs.")
    pr.add_argument("bundle", type=Path, help="Built SD OS bundle directory")
    pr.add_argument("--zig", type=Path, help="Path to Zig 0.15.2+ executable")
    pr.add_argument("--adb", default="adb")
    pr.add_argument("--serial")
    pr.add_argument("--transport", help="Explicit adb transport id (selects one device when serials collide)")
    pr.set_defaults(func=_cmd_provision_sd)

    # install-launcher
    il = sub.add_parser("install-launcher", help="Install the built Natartos SD-boot launcher into /vendor/natartos/.")
    il.add_argument("launcher", type=Path, help="Built Natartos launcher package directory")
    il.add_argument("--adb", default="adb")
    il.add_argument("--serial")
    il.add_argument("--transport", help="Explicit adb transport id (selects one device when serials collide)")
    il.set_defaults(func=_cmd_install_launcher)

    # install-autoboot
    ia = sub.add_parser("install-autoboot", help="Install standalone card-present SD OS auto-boot (with Back-button cancel).")
    ia.add_argument("bundle", type=Path, help="Built SD OS bundle directory")
    ia.add_argument("--zig", type=Path, help="Path to Zig 0.15.2+ executable")
    ia.add_argument("--replace-hook", action="store_true", help="Replace an existing non-stock gps.default.so hook (preserves factory .stock.so)")
    ia.add_argument("--backup-dir", type=Path, help="Directory to save a backup of any replaced hook")
    ia.add_argument("--adb", default="adb")
    ia.add_argument("--serial")
    ia.add_argument("--transport", help="Explicit adb transport id (selects one device when serials collide)")
    ia.set_defaults(func=_cmd_install_autoboot)

    # uninstall-autoboot
    ua = sub.add_parser("uninstall-autoboot", help="Remove card-present SD OS auto-boot and restore factory gps.default.so.")
    ua.add_argument("--restore-hook", type=Path, help="Optional saved gps.default.so hook to restore instead of factory")
    ua.add_argument("--adb", default="adb")
    ua.add_argument("--serial")
    ua.add_argument("--transport", help="Explicit adb transport id (selects one device when serials collide)")
    ua.set_defaults(func=_cmd_uninstall_autoboot)

    return p


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        rc = args.func(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
    sys.exit(rc)


if __name__ == "__main__":
    main()
