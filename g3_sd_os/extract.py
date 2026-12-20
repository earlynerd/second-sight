"""Read-only extraction of supported retail stock inputs from the user's own goggles."""

from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import time

from .constants import (
    KERNEL_IMAGE_SIZE,
    KERNEL_PHYS_START,
    KERNEL_VERSION_PREFIX,
    PAGE_SIZE,
    STOCK_INIT_BIN_SHA256,
    STOCK_IRIS_FIRMWARE_SHA256,
    STOCK_LOGO_SHA256,
    STOCK_MODULES,
    STOCK_SYSTEM_INIT_FILES,
    profile_for_build,
)
from .fdt import normalized_fdt_sha256
from .kallsyms import decode_kallsyms


def adb_cmd(adb: str, serial: str | None = None, transport: str | int | None = None) -> list[str]:
    """Build the base adb command, preferring an explicit transport id.

    With multiple goggles attached under the same adb serial, `-t <transport>`
    selects exactly one device; `-s <serial>` is ambiguous in that case.
    """
    if transport is not None:
        return [adb, "-t", str(transport)]
    if serial:
        return [adb, "-s", serial]
    return [adb]


def list_adb_devices(adb: str = "adb", timeout: int = 10) -> list[dict[str, str]]:
    """Parse `adb devices -l` into a list of {serial, state, ...properties}."""
    res = subprocess.run([adb, "devices", "-l"], capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"adb devices failed: {(res.stderr or res.stdout).strip()}")
    devices: list[dict[str, str]] = []
    for raw in res.stdout.splitlines()[1:]:
        line = raw.strip()
        if not line or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        entry = {"serial": parts[0], "state": parts[1]}
        for token in parts[2:]:
            if ":" in token:
                key, value = token.split(":", 1)
                entry[key] = value
        devices.append(entry)
    return devices


def find_target_transport(adb: str, product: str, timeout: int = 10) -> str | None:
    """Return the ADB transport id of the unique online device with `product:<name>`."""
    matches = [
        d for d in list_adb_devices(adb, timeout=timeout)
        if d.get("state") == "device" and d.get("product") == product
    ]
    if len(matches) > 1:
        raise RuntimeError(f"Multiple online ADB devices match product {product!r}: {matches}")
    if not matches:
        return None
    transport = matches[0].get("transport_id")
    if not transport:
        raise RuntimeError(f"ADB device {matches[0]} has no transport_id")
    return transport


def wait_for_target_transport(
    adb: str, product: str, timeout: float, poll: float = 0.25
) -> str:
    """Wait until exactly one authorized ADB device with `product` is online; return its transport id."""
    deadline = time.monotonic() + timeout
    last_error: str | None = None
    while time.monotonic() < deadline:
        try:
            transport = find_target_transport(adb, product)
            if transport is not None:
                return transport
        except Exception as exc:  # adb server may still be starting
            last_error = str(exc)
        time.sleep(poll)
    detail = f" ({last_error})" if last_error else ""
    raise TimeoutError(f"No authorized ADB device with product {product!r} appeared within {timeout:.0f}s{detail}")


def adb_checked(base: list[str], *args: str, timeout: int = 30) -> bytes:
    res = subprocess.run([*base, *args], capture_output=True, timeout=timeout)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout[:512]).decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"ADB command failed ({' '.join(args)}): {detail or res.returncode}")
    return res.stdout


def adb_shell_text(base: list[str], script: str, timeout: int = 30) -> str:
    return adb_checked(base, "shell", "-T", script, timeout=timeout).decode("utf-8", errors="replace").strip()


def verify_stock_session(base: list[str], *, require_permissive: bool = True) -> dict:
    """Fail-closed verification that the connected device is a supported stock build with root ADB."""
    info = adb_shell_text(
        base,
        (
            "printf 'uid=%s\\nbuild=%s\\nrelease=%s\\nversion=%s\\nenforce=%s\\nboot_id=%s\\ninit_rc=%s\\n' "
            '"$(id -u)" '
            '"$(getprop ro.build.version.incremental)" '
            '"$(uname -r)" '
            '"$(uname -v)" '
            '"$(getenforce 2>/dev/null || echo unknown)" '
            '"$(cat /proc/sys/kernel/random/boot_id)" '
            '"$(getprop ro.boot.init_rc)"'
        ),
    )
    kv = dict(line.split("=", 1) for line in info.splitlines() if "=" in line)
    if kv.get("uid") != "0":
        raise RuntimeError(f"Root ADB shell required (got uid={kv.get('uid')!r})")
    profile = profile_for_build(kv.get("build", ""))
    if kv.get("init_rc"):
        raise RuntimeError(f"Device appears to be running an SD OS (ro.boot.init_rc={kv['init_rc']!r}); reboot to stock first")
    if kv.get("release") != profile.kernel_release or not kv.get("version", "").startswith(KERNEL_VERSION_PREFIX):
        raise RuntimeError(f"Unexpected kernel: {kv.get('release')} {kv.get('version')}")
    if require_permissive and kv.get("enforce", "").lower() != "permissive":
        raise RuntimeError(
            f"SELinux is {kv.get('enforce')!r}; run `toolya selinux permissive --yes` before extracting /dev/mem"
        )
    kv["profile"] = profile
    return kv


def _pull_verified(base: list[str], device_path: str, local_path: Path, expected_sha256: str, timeout: int = 30) -> bytes:
    data = adb_checked(base, "exec-out", f"cat '{device_path}'", timeout=timeout)
    actual = sha256(data).hexdigest()
    if actual != expected_sha256:
        raise ValueError(
            f"Stock file SHA-256 mismatch for {device_path}: got {actual}, expected {expected_sha256}"
        )
    local_path.parent.mkdir(parents=True, exist_ok=True)
    local_path.write_bytes(data)
    return data


def extract_stock_inputs(
    output_dir: Path,
    *,
    adb: str = "adb",
    serial: str | None = None,
    transport: str | int | None = None,
) -> Path:
    """Extract all required stock retail files from the user's own goggles (read-only)."""
    base = adb_cmd(adb, serial, transport)
    session = verify_stock_session(base, require_permissive=True)
    profile = session["profile"]
    output_dir.mkdir(parents=True, exist_ok=True)

    print(f"Verified stock build {profile.build_incremental} ({profile.firmware_version}, boot_id={session['boot_id']})")

    # 1. Verify /init hash on device
    init_hash = adb_shell_text(base, "sha256sum /init | cut -d ' ' -f 1")
    if init_hash != STOCK_INIT_BIN_SHA256:
        raise ValueError(f"Stock /init hash mismatch: got {init_hash}, expected {STOCK_INIT_BIN_SHA256}")

    # 2. Extract warm kernel from /dev/mem and verify embedded kallsyms
    print(f"Streaming {KERNEL_IMAGE_SIZE:,}-byte warm kernel from /dev/mem ...")
    iomem_ok = adb_shell_text(
        base,
        (
            "grep -Eq '^[[:space:]]*00080000-00edffff : Kernel code$' /proc/iomem && "
            "grep -Eq '^[[:space:]]*00f70000-01d2cfff : Kernel data$' /proc/iomem && echo OK"
        ),
    )
    if iomem_ok != "OK":
        raise RuntimeError(f"Kernel physical memory layout in /proc/iomem does not match build {profile.build_incremental}")
    skip_pages = KERNEL_PHYS_START // PAGE_SIZE
    count_pages = KERNEL_IMAGE_SIZE // PAGE_SIZE
    warm_kernel = adb_checked(
        base, "exec-out",
        f"dd if=/dev/mem bs={PAGE_SIZE} skip={skip_pages} count={count_pages} 2>/dev/null",
        timeout=90,
    )
    symbols = decode_kallsyms(warm_kernel, profile=profile)
    (output_dir / "kernel_dump_full.img").write_bytes(warm_kernel)
    print(f"  kernel_dump_full.img verified (kallsyms System.map SHA-256={symbols.sha256[:16]}...)")

    # 3. Extract live FDT, /logo, and Iris display firmware
    print("Extracting live FDT, /logo, and Iris firmware ...")
    fdt_blob = adb_checked(base, "exec-out", "cat '/sys/firmware/fdt'", timeout=30)
    fdt_norm = normalized_fdt_sha256(fdt_blob)
    if fdt_norm != profile.stock_fdt_normalized_sha256:
        raise ValueError(
            f"Stock FDT normalized SHA-256 mismatch for build {profile.build_incremental}: "
            f"got {fdt_norm}, expected {profile.stock_fdt_normalized_sha256}"
        )
    (output_dir / "stock_live.dtb").write_bytes(fdt_blob)
    _pull_verified(base, "/logo", output_dir / "logo", STOCK_LOGO_SHA256, timeout=60)
    for name, digest in STOCK_IRIS_FIRMWARE_SHA256.items():
        _pull_verified(base, f"/vendor/firmware/iris/{name}", output_dir / "iris_firmware" / name, digest)

    # 4. Extract stock init scripts and configuration files
    print("Extracting stock init RCs and configuration files ...")
    for name, (dev_path, digest) in profile.stock_root_files.items():
        _pull_verified(base, dev_path, output_dir / "stock_root" / name, digest)
    for name, digest in STOCK_SYSTEM_INIT_FILES.items():
        _pull_verified(base, f"/system/etc/init/{name}", output_dir / "system_init" / name, digest)
    for name, (dev_path, digest) in profile.stock_config_files.items():
        _pull_verified(base, dev_path, output_dir / "stock_configs" / name, digest)

    # 5. Hash the 28 stock kernel modules directly on device
    print(f"Hashing {len(STOCK_MODULES)} stock kernel modules on device ...")
    mod_paths = " ".join(f"system/lib/modules/{m}.ko" for m in STOCK_MODULES)
    mod_hashes = adb_shell_text(base, f"cd / && sha256sum {mod_paths}", timeout=30)
    lines = [line.strip() for line in mod_hashes.splitlines() if line.strip()]
    if len(lines) != len(STOCK_MODULES):
        raise RuntimeError(f"Expected {len(STOCK_MODULES)} module hashes, got {len(lines)}")
    (output_dir / "modules.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")

    manifest = {
        "extracted_utc": datetime.now(timezone.utc).isoformat(),
        "build": profile.build_incremental,
        "firmware_version": profile.firmware_version,
        "kernel_release": profile.kernel_release,
        "boot_id": session["boot_id"],
        "kernel_dump_sha256": sha256(warm_kernel).hexdigest(),
        "system_map_sha256": symbols.sha256,
        "stock_fdt_sha256": sha256(fdt_blob).hexdigest(),
        "stock_fdt_normalized_sha256": fdt_norm,
        "stock_logo_sha256": STOCK_LOGO_SHA256,
        "module_count": len(lines),
    }
    (output_dir / "extract_manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"Extraction complete -> {output_dir}")
    print("Next step: capture the 576 KiB pre-free .init region via `second-sight capture-init`.")
    return output_dir
