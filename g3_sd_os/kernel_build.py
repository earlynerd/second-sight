"""Single-pass clean-room kernel reconstructor for Goggles 3 retail builds 35808/38460.

Takes the user's own warm /dev/mem kernel dump and pre-free 576 KiB .init
capture, splices them together, applies declarative Linux cold-state resets,
and patches in the minimal set of original ARM64 shims required for SD OS boot.
"""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from struct import pack, unpack_from
from uuid import UUID

from .cold_state import apply_cold_state
from .constants import (
    BuildProfile,
    INIT_OFFSET,
    INIT_SIZE,
    INIT_TEXT_SIZE,
    KERNEL_IMAGE_SIZE,
    KERNEL_PHYS_START,
    RAMOOPS_ADDRESS,
)
from .kallsyms import SymbolMap, decode_kallsyms
from .zig_tools import assemble_relocation_free


ASM_DIR = Path(__file__).with_name("asm")

# Unused zero-filled text padding regions (verified empty before patching)
ENTRY_GIC_OFFSET, ENTRY_GIC_END = 0x0005C0, 0x000680
SD_SHUTDOWN_OFFSET, SD_SHUTDOWN_END = 0x009CC400, 0x009CC600
VISUB_HOLD_OFFSET, VISUB_HOLD_END = 0x009CC600, 0x009CC900
MCTF_CLK_OFFSET, MCTF_CLK_END = 0x009CC900, 0x009CCC00
RAMOOPS_PANIC_OFFSET, RAMOOPS_PANIC_END = 0x009CEF80, 0x009CF000
FIRST_FAULT_OFFSET, FIRST_FAULT_END = 0x009CF300, 0x009CF800
CAMERA_GUARD_OFFSET, CAMERA_GUARD_END = 0x009CF800, 0x009CF880
OPTEE_DRAIN_OFFSET, OPTEE_DRAIN_END = 0x009CF880, 0x009CF980

FIRST_FAULT_RAM_OFFSET = 0xFF000

MCTF_CLOCKS = (
    "mctf_noc_mctf_axi_clk",
    "mctf_noc_mctf_wrap_axi_clk",
    "mctf_noc_mctf_cfg_clk",
    "mctf_noc_mctf_wrap_cfg_clk",
    "mctf_top_hclk",
)


def arm64_branch(source: int, target: int, *, link: bool = False) -> bytes:
    distance = target - source
    if distance % 4 or not -(1 << 27) <= distance < (1 << 27):
        raise ValueError(f"ARM64 branch out of range: {source:#x} -> {target:#x}")
    opcode = 0x94000000 if link else 0x14000000
    return pack("<I", opcode | ((distance // 4) & 0x03FFFFFF))


def _require_zero_pad(image: bytearray, start: int, end: int, symbols: SymbolMap, label: str) -> None:
    if end > symbols.offset("_etext") or any(image[start:end]):
        raise ValueError(f"Expected zero-filled kernel text padding for {label} ({start:#x}..{end:#x})")


def _add_x0_imm12(imm12: int) -> str:
    return pack("<I", 0x91000000 | ((imm12 & 0xFFF) << 10)).hex()


def _adrp_x0(pc: int, target: int) -> str:
    delta = (target >> 12) - (pc >> 12)
    immlo = delta & 0x3
    immhi = (delta >> 2) & 0x7FFFF
    return pack("<I", 0x90000000 | (immlo << 29) | (immhi << 5)).hex()


def _patch_entry_gic_mask(image: bytearray, symbols: SymbolMap, zig: Path) -> dict:
    """Mask inherited GICv3 Group 1 delivery right after MMU enable before __primary_switched."""
    primary_switched = symbols.unique("__primary_switched").address
    virtual_entry_literal = symbols.offset("__primary_switch") + 0x1C
    if unpack_from("<Q", image, virtual_entry_literal)[0] != primary_switched:
        raise ValueError(
            f"Unexpected virtual entry literal in __primary_switch at {virtual_entry_literal:#x}"
        )
    if any(image[ENTRY_GIC_OFFSET:ENTRY_GIC_END]):
        raise ValueError("Expected empty header padding for entry_gic_mask")
    code, labels = assemble_relocation_free(zig, ASM_DIR / "entry_gic_mask.S", ".text.entry_gic_mask")
    if len(code) > ENTRY_GIC_END - ENTRY_GIC_OFFSET or labels["entry_gic_mask"] != 0:
        raise ValueError("Unexpected entry_gic_mask layout")
    addr = symbols.base + ENTRY_GIC_OFFSET
    cont = labels["entry_gic_continue"]
    if code[cont:cont + 4] != bytes(4):
        raise ValueError("Missing entry_gic_continue branch placeholder")
    code[cont:cont + 4] = arm64_branch(addr + cont, primary_switched)
    image[ENTRY_GIC_OFFSET:ENTRY_GIC_OFFSET + len(code)] = code
    image[virtual_entry_literal:virtual_entry_literal + 8] = pack("<Q", addr)
    return {
        "virtual_entry_literal": hex(virtual_entry_literal),
        "code_offset": hex(ENTRY_GIC_OFFSET),
        "bytes": len(code),
    }


def _patch_skip_first_timestamp(image: bytearray, symbols: SymbolMap) -> dict:
    """Skip the first fastboot_timestamp_mark call in start_kernel (safe for kexec handoff)."""
    site_va = symbols.unique("start_kernel").address + 0x34
    target_va = symbols.unique("fastboot_timestamp_mark").address
    expected = arm64_branch(site_va, target_va, link=True)
    off = site_va - symbols.base
    if bytes(image[off:off + 4]) != expected:
        raise ValueError(f"Unexpected instruction at start_kernel+0x34 ({off:#x})")
    image[off:off + 4] = bytes.fromhex("1f2003d5")  # nop
    return {"site": hex(site_va), "image_offset": hex(off)}


def _patch_skip_default_crashkernel(image: bytearray, symbols: SymbolMap) -> dict:
    """Skip DJI's hardcoded 12 MiB crashkernel fallback when crashkernel= is omitted."""
    fn = "arm64_memblock_init"
    fn_va = symbols.unique(fn).address
    # Verify parse_crashkernel failure/zero checks + hardcoded 0xc00000 fallback
    # and the existing skip branch at +0x2d0 targeting +0x378 (memblock_end_of_DRAM).
    symbols.check_instructions(
        image,
        fn,
        0x250,
        "60000035"  # cbnz w0, +0x25c
        "a04340f9"  # ldr x0, [x29, #0x80]
        "000100b5"  # cbnz x0, +0x278
        "40f0ffb0"  # adrp x0, ... (default crash_size printk)
        "0218a0d2", # mov x2, #0xc00000
    )
    skip_target = fn_va + 0x378
    symbols.check_instructions(
        image,
        fn,
        0x2D0,
        arm64_branch(fn_va + 0x2D0, skip_target).hex(),
    )
    site_va = fn_va + 0x25C
    site_off = site_va - symbols.base
    image[site_off:site_off + 4] = arm64_branch(site_va, skip_target)
    return {
        "function": fn,
        "site": hex(site_va),
        "target": hex(skip_target),
        "reclaimed_bytes": 12 * 1024 * 1024,
    }


def _patch_unrd_regular_file(image: bytearray, symbols: SymbolMap) -> dict:
    """Restrict /dev/unrd to regular files (S_IFREG) so SD-backed unrd works without block devices."""
    fn = "unrd_context_init.isra.14"
    # Verify: f_inode->i_mode & S_IFMT == S_IFBLK (0x6000) -> b.ne reject
    symbols.check_instructions(
        image,
        fn,
        0x500,
        "601240f9"  # ldr x0, [x19, #0x20]   (file->f_inode)
        "00004079"  # ldrh w0, [x0]          (inode->i_mode)
        "000c1412"  # and w0, w0, #0xf000    (S_IFMT)
        "1f184071"  # cmp w0, #6, lsl #12    (S_IFBLK)
        "e1110054", # b.ne reject
    )
    off = symbols.offset(fn) + 0x50C
    before = bytes(image[off:off + 4])
    after = bytes.fromhex("1f204071")  # cmp w0, #8, lsl #12 (S_IFREG)
    image[off:off + 4] = after
    return {
        "function": fn,
        "image_offset": hex(off),
        "before": before.hex(),
        "after": after.hex(),
    }


def _patch_emmc_tuning_save_guard(image: bytearray, symbols: SymbolMap) -> dict:
    """Clear sdhci_dji_ops.save_tuning so eMMC boot0 is never written during probe."""
    off = symbols.offset("sdhci_dji_ops") + 0xC8
    before = bytes(image[off:off + 8])
    image[off:off + 8] = bytes(8)
    return {"symbol": "sdhci_dji_ops", "field_offset": "0xc8", "image_offset": hex(off), "before": before.hex(), "after": bytes(8).hex()}


def _patch_panel_shutdown_guard(image: bytearray, symbols: SymbolMap) -> dict:
    """Add NULL guard to gls_panel_platform_shutdown."""
    fn = "gls_panel_platform_shutdown"
    symbols.check_instructions(
        image, fn, 0x0,
        "fd7bbda9c19900d0fd030091f35301a9f51300f933e040f9005440f97f0200eba0000054"
        "f35341a9f51340f9fd7bc3a8c0035fd6",
    )
    symbols.check_instructions(image, fn, 0x3C, "94a22b91")
    symbols.check_instructions(image, fn, 0x44, "94e21291")
    off = symbols.offset(fn)
    edits = {
        0x3C: bytes.fromhex("53ffffb4"),  # cbz x19, shutdown+0x24
        0x44: bytes.fromhex("94823e91"),  # add x20, x20, #0xfa0
    }
    for rel, new in edits.items():
        image[off + rel:off + rel + len(new)] = new
    return {"function": fn, "edits": {hex(off + k): v.hex() for k, v in edits.items()}}


def _patch_ramoops_panic(image: bytearray, symbols: SymbolMap, zig: Path) -> dict:
    """Enable native dmesg panic record allocation in reserved ramoops RAM."""
    probe = "ramoops_probe"
    allocator = "ramoops_init_przs.part.9.constprop.19"
    symbols.check_instructions(image, probe, 0x100, "640e40f924b300f9")
    symbols.check_instructions(image, probe, 0x130, "661e44a9661c00a93fb300f9662a40f9058f19f8")
    symbols.check_instructions(image, probe, 0x4B8, "818240b900008052949a00f99f2a01b9")
    symbols.check_instructions(image, allocator, 0, "fd7bb7a9fd030091f55b02a9f76303a9")
    _require_zero_pad(image, RAMOOPS_PANIC_OFFSET, RAMOOPS_PANIC_END, symbols, "ramoops_panic")

    site = symbols.offset(probe) + 0x4B8
    code, labels = assemble_relocation_free(zig, ASM_DIR / "ramoops_panic_alloc.S", ".text.ramoops_panic_alloc")
    if len(code) > RAMOOPS_PANIC_END - RAMOOPS_PANIC_OFFSET:
        raise ValueError("ramoops_panic_alloc exceeds padding")
    base_va = symbols.base + RAMOOPS_PANIC_OFFSET
    for label, target, link in (
        ("ramoops_allocate_call", symbols.unique(allocator).address, True),
        ("ramoops_resume_probe", symbols.base + site + 4, False),
        ("ramoops_dump_call", symbols.unique("kmsg_dump").address, True),
        ("ramoops_save_panic_resume", symbols.unique("save_panic_info").address, False),
    ):
        idx = labels[label]
        if code[idx:idx + 4] != bytes(4):
            raise ValueError(f"Unexpected ramoops branch placeholder {label}")
        code[idx:idx + 4] = arm64_branch(base_va + idx, target, link=link)

    early_dump = base_va + labels["ramoops_early_dump"]
    panic_info_call = symbols.offset("panic") + 0x158
    expected_call = arm64_branch(symbols.base + panic_info_call, symbols.unique("save_panic_info").address, link=True)
    if bytes(image[panic_info_call:panic_info_call + 4]) != expected_call:
        raise ValueError("Unexpected vendor save_panic_info call in panic()")

    image[symbols.offset(probe) + 0x138:symbols.offset(probe) + 0x13C] = bytes.fromhex("1f2003d5")
    image[site:site + 4] = arm64_branch(symbols.base + site, base_va)
    image[panic_info_call:panic_info_call + 4] = arm64_branch(symbols.base + panic_info_call, early_dump, link=True)
    image[RAMOOPS_PANIC_OFFSET:RAMOOPS_PANIC_OFFSET + len(code)] = code
    return {"code_offset": hex(RAMOOPS_PANIC_OFFSET), "bytes": len(code), "native_slots": 1}


def _patch_first_fault(image: bytearray, symbols: SymbolMap, zig: Path, attempt: str) -> dict:
    """Record first kernel panic/fault/serror/die into reserved RAM."""
    hooks = (
        ("panic", "panic", "fd7bb2a9"),
        ("die_kernel_fault", "fault", "fd7bb4a9"),
        ("arm64_serror_panic", "serror", "fd7bb4a9"),
        ("die", "die", "fd7bb3a9"),
    )
    _require_zero_pad(image, FIRST_FAULT_OFFSET, FIRST_FAULT_END, symbols, "first_fault")
    if unpack_from("<I", image, symbols.offset("system_state"))[0] != 0:
        raise ValueError("Expected cold system_state == 0 before arming first_fault")
    for name, _, expected in hooks:
        symbols.check_instructions(image, name, 0, expected)

    code, entries = assemble_relocation_free(zig, ASM_DIR / "first_fault.S", ".text.first_fault")
    if len(code) > FIRST_FAULT_END - FIRST_FAULT_OFFSET:
        raise ValueError("first_fault exceeds padding")

    token = int(attempt[:16], 16)
    base_va = symbols.base + FIRST_FAULT_OFFSET
    anchor = base_va + entries["fault_anchor"]
    literals = {
        "fault_state_delta": symbols.unique("system_state").address - anchor,
        "fault_physvirt_delta": symbols.unique("physvirt_offset").address - anchor,
        "fault_physical": RAMOOPS_ADDRESS + FIRST_FAULT_RAM_OFFSET,
        "fault_token": token,
    }
    for name, value in literals.items():
        off = entries[name]
        if code[off:off + 8] != bytes(8):
            raise ValueError(f"Unexpected literal placeholder {name}")
        code[off:off + 8] = pack("<Q", value & ((1 << 64) - 1))

    for name, label, expected in hooks:
        addr = symbols.unique(name).address
        resume = entries[label + "_resume"]
        if code[resume - 4:resume].hex() != expected or code[resume:resume + 4] != bytes(4):
            raise ValueError(f"first_fault shim does not replay prologue of {name}")
        code[resume:resume + 4] = arm64_branch(base_va + resume, addr + 4)
        off = addr - symbols.base
        image[off:off + 4] = arm64_branch(addr, base_va + entries[label + "_entry"])

    image[FIRST_FAULT_OFFSET:FIRST_FAULT_OFFSET + len(code)] = code
    return {"code_offset": hex(FIRST_FAULT_OFFSET), "bytes": len(code), "token": hex(token)}


def _patch_camera_guard(image: bytearray, symbols: SymbolMap, zig: Path) -> dict:
    """Guard VTX acquisition and release when MCTF/camera initializes on SD."""
    vtx = symbols.unique("vtx_core_online_get").address
    hook = vtx + 0x18
    power = symbols.unique("vtx_core_s_power").address
    release_call = power + 0x6C
    release = symbols.unique("vtx_core_online_put").address
    mc, = [s for s in symbols.by_name["mc"] if s.kind.lower() == "b"]
    if mc.address != symbols.profile.mctf_context_address:
        raise ValueError(
            f"Unexpected build {symbols.profile.build_incremental} MCTF context symbol "
            f"address {mc.address:#x} (expected {symbols.profile.mctf_context_address:#x})"
        )

    symbols.check_instructions(image, "mctf2_wrap_hw_init", 0xC, "f38800b061b646f9")
    symbols.check_instructions(image, "vtx_core_online_get", 0x18, "930100b4")
    symbols.check_instructions(image, "vtx_core_online_get", 0x48, "e00313aa")
    symbols.check_instructions(image, "vtx_core_s_power", 0x38, "80a202f9")
    symbols.check_instructions(image, "vtx_core_s_power", 0x68, "80a242f9" + arm64_branch(release_call, release, link=True).hex())
    _require_zero_pad(image, CAMERA_GUARD_OFFSET, CAMERA_GUARD_END, symbols, "sd_camera_guard")

    code, labels = assemble_relocation_free(zig, ASM_DIR / "sd_camera_guard.S", ".text.sd_camera_guard")
    if len(code) > CAMERA_GUARD_END - CAMERA_GUARD_OFFSET or labels["sd_camera_guard"] != 0:
        raise ValueError("Unexpected sd_camera_guard layout")
    base_va = symbols.base + CAMERA_GUARD_OFFSET
    for label, target in (("vtx_continue", vtx + 0x1C), ("vtx_unavailable", vtx + 0x48), ("vtx_release", release)):
        slot = labels[label]
        if code[slot:slot + 4] != bytes(4):
            raise ValueError(f"Expected empty branch placeholder at {label}")
        code[slot:slot + 4] = arm64_branch(base_va + slot, target)
    slot = labels["mctf_context_delta"]
    if code[slot:slot + 8] != bytes(8):
        raise ValueError("Expected empty mctf_context_delta placeholder")
    code[slot:slot + 8] = pack("<q", mc.address - (base_va + slot))

    image[hook - symbols.base:hook - symbols.base + 4] = arm64_branch(hook, base_va)
    image[release_call - symbols.base:release_call - symbols.base + 4] = arm64_branch(
        release_call, base_va + labels["sd_camera_release"], link=True
    )
    image[CAMERA_GUARD_OFFSET:CAMERA_GUARD_OFFSET + len(code)] = code
    return {"code_offset": hex(CAMERA_GUARD_OFFSET), "bytes": len(code)}


def _patch_sd_root_shutdown(image: bytearray, symbols: SymbolMap, zig: Path, root_uuid: UUID) -> dict:
    """Remount the SD ext4 root read-only during orderly reboot/halt/power-off."""
    for name, off, expected in (
        ("__dentry_path", 0xAC, "02a0009143fcdfc8"),
        ("fs_context_for_reconfigure", 0x10, "005440f9e303022ae203042a44008052001440f9"),
        ("do_emergency_remount_callback", 0xC, "14c00191"),
        ("do_emergency_remount_callback", 0x1C, "603640f9c00000b4617e40f9810000b4612a40f94100e836"),
        ("do_mount", 0x4F0, "e03243f9"),
        ("ext4_mark_recovery_complete.isra.57", 0x14, "01a042f9223440f9"),
        ("unrd_flush.isra.24", 0xDC, "da0640f95f0740b1"),
    ):
        symbols.check_instructions(image, name, off, expected)
    unrd_lock = symbols.unique("unrd_main_lock").address
    unrd_procs = symbols.unique("procs").address
    if unrd_procs != symbols.unique("dev_refcnt").address + 8:
        raise ValueError("Unexpected unrd procs layout relative to dev_refcnt")
    symbols.check_instructions(
        image,
        "unrd_open",
        0x20,
        arm64_branch(symbols.unique("unrd_open").address + 0x20, symbols.unique("_mutex_lock").address, link=True).hex(),
    )
    _require_zero_pad(image, SD_SHUTDOWN_OFFSET, SD_SHUTDOWN_END, symbols, "sd_root_shutdown")

    code, labels = assemble_relocation_free(zig, ASM_DIR / "sd_root_shutdown.S", ".text.sd_root_shutdown")
    if len(code) > SD_SHUTDOWN_END - SD_SHUTDOWN_OFFSET or labels["sd_root_shutdown"] != 0:
        raise ValueError("Unexpected sd_root_shutdown layout")

    calls = (
        "kern_path", "strcmp", "memcmp", "_mutex_lock", "filp_close", "_mutex_unlock",
        "down_write", "ns_capable", "fs_context_for_reconfigure",
        "parse_monolithic_mount_data", "reconfigure_super", "put_fs_context", "up_write", "printk", "path_put",
    )
    base_va = symbols.base + SD_SHUTDOWN_OFFSET
    shutdown = symbols.unique("device_shutdown").address
    for label, target, link in (
        *((f"call_{name}", symbols.unique(name).address, True) for name in calls),
        ("call_fs_type_strcmp", symbols.unique("strcmp").address, True),
        ("tail_device_shutdown", shutdown, False),
    ):
        idx = labels[label]
        if code[idx:idx + 4] != bytes(4):
            raise ValueError(f"Unexpected branch placeholder at {label}")
        code[idx:idx + 4] = arm64_branch(base_va + idx, target, link=link)

    uuid_off = labels["sd_root_uuid"]
    if code[uuid_off:uuid_off + 16] != bytes(16):
        raise ValueError("Expected empty sd_root_uuid slot")
    code[uuid_off:uuid_off + 16] = root_uuid.bytes

    for label, target in (("sd_unrd_lock", unrd_lock), ("sd_unrd_procs", unrd_procs)):
        idx = labels[label]
        if code[idx:idx + 8] != bytes(8):
            raise ValueError(f"Expected empty {label} slot")
        code[idx:idx + 8] = pack("<Q", target)

    subtree_off = labels["sd_root_subtree"]
    template_subtree = b".g3-android-BUILD\0"
    target_subtree = symbols.profile.subtree_name.encode("ascii") + b"\0"
    if len(target_subtree) != len(template_subtree) or bytes(code[subtree_off:subtree_off + len(template_subtree)]) != template_subtree:
        raise ValueError("Unexpected sd_root_subtree slot in sd_root_shutdown.S")
    code[subtree_off:subtree_off + len(target_subtree)] = target_subtree

    for name, call_off in (("kernel_restart", 0x54), ("kernel_halt", 0x30), ("kernel_power_off", 0x30)):
        site = symbols.unique(name).address + call_off
        symbols.check_instructions(image, name, call_off, arm64_branch(site, shutdown, link=True).hex())
        off = site - symbols.base
        image[off:off + 4] = arm64_branch(site, base_va, link=True)

    image[SD_SHUTDOWN_OFFSET:SD_SHUTDOWN_OFFSET + len(code)] = code
    return {"code_offset": hex(SD_SHUTDOWN_OFFSET), "bytes": len(code), "root_uuid": str(root_uuid)}


def _patch_visub_hold(image: bytearray, symbols: SymbolMap, zig: Path) -> dict:
    """Hold VISUB power domain across kexec until camera aggregate binds or delayed clock work runs."""
    hardlink_bind = symbols.unique("hardlink_bind").address
    hardlink_call = arm64_branch(hardlink_bind + 0x1C, symbols.unique("component_bind_all").address, link=True).hex()
    for name, off, expected in (
        ("pd_property_parse", 0x68, "62421b91"),
        ("pd_property_parse", 0x124, "a16740b90000a8523f00006be2179f1a010080d2e00313aa"),
        ("pd_property_parse", 0x2A8, "62a21b91"),
        ("pm_genpd_init", 0xD0, "77be02f9"),
        ("hardlink_bind", 0x1C, hardlink_call + "f303002ac0000034"),
        ("clk_disable_unused_init", 0x10, "037d80d2"),
        ("genpd_power_off_unused", 0x50, "73ba45f973e214d161e2149162021691df0201eb80008052"),
        ("genpd_power_off_work_fn", 0xC, "130016d1017840f9e00313aa210040f920003fd6"),
        ("genpd_power_off_work_fn", 0x30, "613a43f9e00313aa210c40f920003fd6"),
    ):
        symbols.check_instructions(image, name, off, expected)
    _require_zero_pad(image, VISUB_HOLD_OFFSET, VISUB_HOLD_END, symbols, "sd_visub_hold")

    code, labels = assemble_relocation_free(zig, ASM_DIR / "sd_visub_hold.S", ".text.sd_visub_hold")
    if len(code) > VISUB_HOLD_END - VISUB_HOLD_OFFSET or labels["sd_visub_register"] != 0:
        raise ValueError("Unexpected sd_visub_hold layout")
    base_va = symbols.base + VISUB_HOLD_OFFSET

    for label, target, link in (
        ("tail_pm_genpd_init", symbols.unique("pm_genpd_init").address, False),
        ("call_ktime_get", symbols.unique("ktime_get").address, True),
        ("call_misc_register", symbols.unique("misc_register").address, True),
        ("tail_clk_disable_unused", symbols.unique("clk_disable_unused").address + 4, False),
        ("call_mutex_lock", symbols.unique("_mutex_lock").address, True),
        ("call_mutex_unlock", symbols.unique("_mutex_unlock").address, True),
        ("call_queue_work_on", symbols.unique("queue_work_on").address, True),
    ):
        idx = labels[label]
        if code[idx:idx + 4] != bytes(4):
            raise ValueError(f"Unexpected VISUB branch placeholder {label}")
        code[idx:idx + 4] = arm64_branch(base_va + idx, target, link=link)

    for label, target in (
        ("sd_visub_governor", base_va + labels["sd_visub_power_down_ok"]),
        ("sd_visub_gpd_list", symbols.unique("gpd_list").address),
        ("sd_visub_gpd_lock", symbols.unique("gpd_list_lock").address),
        ("sd_visub_pm_wq", symbols.unique("pm_wq").address),
    ):
        idx = labels[label]
        if code[idx:idx + 8] != bytes(8):
            raise ValueError(f"Unexpected VISUB pointer placeholder {label}")
        code[idx:idx + 8] = pack("<Q", target)

    for name, off, original, label in (
        ("pd_property_parse", 0x13C, "pm_genpd_init", "sd_visub_register"),
        ("hardlink_bind", 0x64, "misc_register", "sd_visub_hardlink_register"),
        ("clk_disable_unused", 0, None, "sd_visub_expire"),
    ):
        site = symbols.unique(name).address + off
        expected = arm64_branch(site, symbols.unique(original).address, link=True).hex() if original else "fd7bbda9"
        symbols.check_instructions(image, name, off, expected)
        image[site - symbols.base:site - symbols.base + 4] = arm64_branch(
            site, base_va + labels[label], link=original is not None
        )

    image[VISUB_HOLD_OFFSET:VISUB_HOLD_OFFSET + len(code)] = code
    return {"code_offset": hex(VISUB_HOLD_OFFSET), "bytes": len(code)}


def _patch_mctf_clocks(image: bytearray, symbols: SymbolMap, zig: Path) -> dict:
    """Clock the five stock MCTF gates around SCMI power-domain transitions."""
    pd_parse = symbols.unique("pd_property_parse").address
    power_off = symbols.unique("scmi_pd_power_off").address
    power_on = symbols.unique("scmi_pd_power_on").address
    pd_assign = (
        _add_x0_imm12(power_off)
        + "60f602f9"
        + _adrp_x0(pd_parse + 0xC0, power_on)
        + "22008052"
        + _add_x0_imm12(power_on)
        + "60fa02f9"
    )
    clk_prep_bl = arm64_branch(
        symbols.unique("clk_bulk_prepare").address + 0x30,
        symbols.unique("clk_prepare").address,
        link=True,
    ).hex()
    clk_en_bl = arm64_branch(
        symbols.unique("clk_bulk_enable").address + 0x30,
        symbols.unique("clk_enable").address,
        link=True,
    ).hex()
    for name, off, expected in (
        ("pd_property_parse", 0x68, "62421b91"),
        ("pd_property_parse", 0xB8, pd_assign),
        ("pd_property_parse", 0x2A8, "62a21b91"),
        ("clk_bulk_put", 0x20, "800640f9"),
        ("clk_bulk_prepare", 0x2C, "800640f9" + clk_prep_bl),
        ("clk_bulk_enable", 0x2C, "800640f9" + clk_en_bl),
    ):
        symbols.check_instructions(image, name, off, expected)
    _require_zero_pad(image, MCTF_CLK_OFFSET, MCTF_CLK_END, symbols, "sd_mctf_clocks")
    if symbols.by_name.get("of_node_put") or symbols.by_name.get("of_node_get"):
        raise ValueError("Expected static retail OF tree")

    code, labels = assemble_relocation_free(zig, ASM_DIR / "sd_mctf_clocks.S", ".text.sd_mctf_clocks")
    if len(code) > MCTF_CLK_END - MCTF_CLK_OFFSET or labels["sd_mctf_register"] != 0:
        raise ValueError("Unexpected sd_mctf_clocks layout")
    table = labels["sd_mctf_clock_names"]
    for idx, clk in enumerate(MCTF_CLOCKS):
        name_off = table + unpack_from("<I", code, table + 4 * idx)[0]
        if code[name_off:].split(b"\0", 1)[0] != clk.encode("ascii"):
            raise ValueError(f"Unexpected MCTF clock name at index {idx}")

    base_va = symbols.base + MCTF_CLK_OFFSET
    visub_va = symbols.base + VISUB_HOLD_OFFSET
    clk_calls = ("clk_bulk_prepare", "clk_bulk_enable", "clk_bulk_disable", "clk_bulk_unprepare", "clk_bulk_put")
    for label, target, link in (
        ("tail_visub_register", visub_va, False),
        ("tail_power_on", symbols.unique("scmi_pd_power_on").address, False),
        ("tail_power_off", symbols.unique("scmi_pd_power_off").address, False),
        ("call_find_mctf_node", symbols.unique("of_find_compatible_node").address, True),
        ("call_clk_get_by_name", symbols.unique("of_clk_get_by_name").address, True),
        *((f"call_{name}", symbols.unique(name).address, True) for name in clk_calls),
    ):
        idx = labels[label]
        if code[idx:idx + 4] != bytes(4):
            raise ValueError(f"Unexpected MCTF branch placeholder {label}")
        code[idx:idx + 4] = arm64_branch(base_va + idx, target, link=link)

    site_off = 0x13C
    site = symbols.unique("pd_property_parse").address + site_off
    symbols.check_instructions(image, "pd_property_parse", site_off, arm64_branch(site, visub_va, link=True).hex())
    image[site - symbols.base:site - symbols.base + 4] = arm64_branch(site, base_va, link=True)
    image[MCTF_CLK_OFFSET:MCTF_CLK_OFFSET + len(code)] = code
    return {"code_offset": hex(MCTF_CLK_OFFSET), "bytes": len(code), "clocks": list(MCTF_CLOCKS)}


def _patch_optee_shm_drain(image: bytearray, symbols: SymbolMap, zig: Path) -> dict:
    """Drain stale OP-TEE SHM cache entries across kexec before optee_enable_shm_cache()."""
    init_fn = "optee_driver_init"
    enable_fn = "optee_enable_shm_cache"
    disable_fn = "optee_disable_shm_cache"
    site_off = 0x374
    site_va = symbols.unique(init_fn).address + site_off
    enable_va = symbols.unique(enable_fn).address

    # Verify optee_driver_init+0x374 calls optee_enable_shm_cache and confirm
    # optee->invoke_fn (+0x10) and OPTEE_SMC_DISABLE_SHM_CACHE (0xb200000a).
    symbols.check_instructions(image, init_fn, site_off, arm64_branch(site_va, enable_va, link=True).hex())
    symbols.check_instructions(image, enable_fn, 0x90, "880a40f9")
    symbols.check_instructions(image, disable_fn, 0x4C, "a80a40f9400180d20040b6f2")
    _require_zero_pad(image, OPTEE_DRAIN_OFFSET, OPTEE_DRAIN_END, symbols, "sd_optee_drain")

    code, labels = assemble_relocation_free(zig, ASM_DIR / "sd_optee_drain.S", ".text.sd_optee_drain")
    if len(code) > OPTEE_DRAIN_END - OPTEE_DRAIN_OFFSET or labels["sd_optee_drain"] != 0:
        raise ValueError("Unexpected sd_optee_drain layout")

    base_va = symbols.base + OPTEE_DRAIN_OFFSET
    tail = labels["sd_optee_tail_enable"]
    if code[tail:tail + 4] != bytes(4):
        raise ValueError("Missing sd_optee_tail_enable placeholder")
    code[tail:tail + 4] = arm64_branch(base_va + tail, enable_va, link=False)

    image[OPTEE_DRAIN_OFFSET:OPTEE_DRAIN_OFFSET + len(code)] = code
    image[site_va - symbols.base:site_va - symbols.base + 4] = arm64_branch(site_va, base_va, link=True)
    return {
        "site": hex(site_va),
        "code_offset": hex(OPTEE_DRAIN_OFFSET),
        "bytes": len(code),
    }


def build_kernel_image(
    warm_kernel: bytes,
    init_capture: bytes,
    root_uuid: UUID,
    attempt: str,
    zig: Path,
    profile: BuildProfile | None = None,
) -> tuple[bytes, SymbolMap, dict]:
    """Assemble and patch a complete retail SD OS kernel Image in one pass."""
    if len(warm_kernel) != KERNEL_IMAGE_SIZE:
        raise ValueError(f"Expected {KERNEL_IMAGE_SIZE:,}-byte warm kernel dump, got {len(warm_kernel):,}")
    if len(init_capture) != INIT_SIZE:
        raise ValueError(f"Expected {INIT_SIZE:,}-byte .init capture, got {len(init_capture):,}")

    symbols = decode_kallsyms(warm_kernel, profile=profile)
    profile = symbols.profile

    init_text_sha = sha256(init_capture[:INIT_TEXT_SIZE]).hexdigest()
    if init_text_sha != profile.init_text_sha256:
        raise ValueError(
            f"Captured .init.text SHA-256 mismatch for build {profile.build_incremental}: "
            f"got {init_text_sha}, expected {profile.init_text_sha256}. "
            "The .init capture may have occurred after free_initmem() wiped the init pages."
        )

    # 1. Splice user's pre-free 576 KiB .init capture into user's warm kernel dump
    image = bytearray(warm_kernel)
    image[INIT_OFFSET:INIT_OFFSET + INIT_SIZE] = init_capture

    # 2. Apply declarative cold-state resets (page tables, BSS, ro_after_init, init_data, data)
    cold_report = apply_cold_state(image, symbols)

    # 3. Apply the minimal set of original ARM64 shims and guards
    patches = {
        "entry_gic_mask": _patch_entry_gic_mask(image, symbols, zig),
        "skip_first_timestamp": _patch_skip_first_timestamp(image, symbols),
        "skip_default_crashkernel": _patch_skip_default_crashkernel(image, symbols),
        "unrd_regular_file": _patch_unrd_regular_file(image, symbols),
        "emmc_tuning_save_guard": _patch_emmc_tuning_save_guard(image, symbols),
        "panel_shutdown_guard": _patch_panel_shutdown_guard(image, symbols),
        "ramoops_panic": _patch_ramoops_panic(image, symbols, zig),
        "first_fault": _patch_first_fault(image, symbols, zig, attempt),
        "sd_camera_guard": _patch_camera_guard(image, symbols, zig),
        "sd_root_shutdown": _patch_sd_root_shutdown(image, symbols, zig, root_uuid),
        "sd_visub_hold": _patch_visub_hold(image, symbols, zig),
        "sd_mctf_clocks": _patch_mctf_clocks(image, symbols, zig),
        "sd_optee_drain": _patch_optee_shm_drain(image, symbols, zig),
    }

    result = bytes(image)
    report = {
        "build": profile.build_incremental,
        "kernel_release": profile.kernel_release,
        "image_bytes": len(result),
        "image_sha256": sha256(result).hexdigest(),
        "system_map_sha256": symbols.sha256,
        "init_text_sha256": init_text_sha,
        "selinux_state_phys": hex(KERNEL_PHYS_START + symbols.offset("selinux_state")),
        "cold_state": cold_report,
        "patches": patches,
    }
    return result, symbols, report
