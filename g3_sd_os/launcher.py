"""Compile the Natartos SD-boot menu module and package vendor-stage/ locally."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re
from uuid import UUID

from .constants import DT_EMMC, DT_SD, KEXEC_MEM_MAX, KEXEC_MEM_MIN, profile_for_release, render_profile_script
from .fdt import parse_fdt
from .zig_tools import compile_shared_aarch64, compile_static_aarch64


C_DIR = Path(__file__).with_name("c")
SCRIPTS_DIR = Path(__file__).with_name("scripts")
BOOT_FILES = ("Image", "retail-ram.dtb", "rootfs.cpio.gz")


def build_launcher_package(
    bundle_dir: Path,
    output_dir: Path,
    natartos_dir: Path,
    zig: Path,
) -> Path:
    """Compile mod_sd_boot.so, g3_sd_boot, stop_stock_mic_dma and assemble vendor-stage/."""
    manifest = json.loads((bundle_dir / "manifest.json").read_text(encoding="utf-8"))
    profile = profile_for_release(manifest.get("stock_release", ""))
    if manifest.get("load_window") != {"start": KEXEC_MEM_MIN, "end_inclusive": KEXEC_MEM_MAX}:
        raise ValueError("Unexpected kexec load window in bundle manifest")

    include_dir = natartos_dir / "include"
    if not (include_dir / "natartos_common.h").is_file():
        raise FileNotFoundError(
            f"Natartos headers not found at {include_dir / 'natartos_common.h'}. "
            "Pass --natartos /path/to/natartos."
        )

    bootargs = manifest["bootargs"]
    if (
        not re.fullmatch(r"[ -~]{1,2047}", bootargs)
        or f"g3_attempt={manifest['attempt']}" not in bootargs.split()
        or "rdinit=/init" not in bootargs.split()
    ):
        raise ValueError("Invalid bootargs in bundle manifest")

    root_uuid = str(UUID(manifest["sd_android"]["root_uuid"]))
    payloads: dict[str, bytes] = {}
    for name in BOOT_FILES:
        data = (bundle_dir / name).read_bytes()
        expected = manifest["files"][name]
        if len(data) != expected["bytes"] or sha256(data).hexdigest() != expected["sha256"]:
            raise ValueError(f"{name} does not match bundle manifest")
        payloads[name] = data

    # Safety re-checks before packaging for /vendor/natartos/sd-boot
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

    if output_dir.exists():
        raise FileExistsError(f"Launcher output directory already exists: {output_dir}")
    mods_dir = output_dir / "mods"
    stage_dir = output_dir / "vendor-stage"
    mods_dir.mkdir(parents=True)
    stage_dir.mkdir(parents=True)

    compile_shared_aarch64(
        zig,
        C_DIR / "natartos_sd_boot" / "mod.c",
        mods_dir / "mod_sd_boot.so",
        soname="mod_sd_boot.so",
        include_dirs=(include_dir,),
    )
    compile_static_aarch64(zig, C_DIR / "natartos_sd_boot" / "worker.c", stage_dir / "g3_sd_boot")
    compile_static_aarch64(zig, C_DIR / "stop_stock_mic_dma.c", stage_dir / "stop_stock_mic_dma")

    for src_name, dst_name in (
        ("natartos_run.sh", "run.sh"),
        ("stock_transition.sh", "stock_transition.sh"),
    ):
        (stage_dir / dst_name).write_bytes(render_profile_script(src_name, profile))
    (stage_dir / "request.sh").write_bytes(
        (SCRIPTS_DIR / "natartos_request.sh").read_bytes().replace(b"\r\n", b"\n")
    )

    for name, blob in payloads.items():
        (stage_dir / name).write_bytes(blob)

    checksums = "".join(f"{sha256(blob).hexdigest()}  {name}\n" for name, blob in payloads.items())
    (stage_dir / "payload.sha256").write_bytes(checksums.encode("ascii"))
    return output_dir
