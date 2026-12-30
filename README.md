# Second Sight

Clean-room SD card operating system builder for the **DJI Goggles 3** (retail firmware **01.00.1500** / build **35808** and **01.00.1600** / build **38460**).

**Zero proprietary DJI binaries, firmware, or configuration files are distributed in this repository.** Every proprietary file is extracted directly from your own goggles and transformed locally on your machine using declarative Linux 5.4.123-rt59 cold-state rules and original ARM64 assembly/C helpers.

> **Disclaimer & Risk Notice**
> - This is an independent, non-commercial research and interoperability tool — **not affiliated with, endorsed by, or supported by DJI**.
> - **Use on your own hardware only, entirely at your own risk.** This software is provided **as-is, without warranty of any kind** (see [LICENSE](LICENSE)). Modifying your goggles may void your warranty or violate manufacturer terms of service.
> - **Do not update past `01.00.1600` (build `38460`).** Newer DJI firmware releases are unsupported and may block ADB access; all commands fail-closed on any build other than `35808` (`01.00.1500`) or `38460` (`01.00.1600`).
> - Second Sight does **not** bypass Secure Boot, firmware signing, flight-safety checks, NFZ restrictions, or RF regulatory limits.
> - **Experimental status:** Bench-tested on **Windows** and **Linux** against retail builds `35808` (`01.00.1500`) and `38460` (`01.00.1600`), including live extraction, pre-free `.init` capture, full SD-card provisioning/boot, and `zram0` swap + `deferred_initcalls` runtime parity (see [Verification status](#verification-status)). macOS falls back to running Toolya directly. Always keep battery >= 25% and any aircraft powered off during setup and capture reboots.

## What this builds

A self-contained base SD card OS that boots via `kexec` automatically whenever your provisioned SD card is inserted (tap or hold the **Back** button once the stock wallpaper appears to cancel and stay on stock), or optionally from the **Natartos More menu**, leaving internal eMMC untouched and disabled in the incoming device tree:
- Stock UI, **Real View** (enter & exit), and the full normal service graph for your firmware (`35808` or `38460`), including `interconnect_service` (via dynamically forwarded read-only stock hardware/identity bootargs), while keeping `dji_upgrade`, `dji_sec`, and `dji_amt` excluded.
- Working **OP-TEE + `tee-supplicant` + DSP 0/1** firmware loading across `kexec` via an ARM64 SHM-cache drain shim (`sd_optee_drain`), so `ss_dsp_manager` and Real View work unmodified without enabling `dji_sec`/`dji_amt` or touching internal eMMC.
- Dedicated `G3ROOT` (ext4), `G3VENDOR` (ext4), and shared `G3VIDEO` (exFAT) DVR storage.
- Unauthenticated root ADB (`G3SDADB`) over USB for your own mods and development.
- Pre-`kexec` hardware quiescing (camera `VISUB`/`MCTF`, wireless mic DMA, SDR UART DMA, display VOPs, and `f5f0f000.ddr_trace` / `sys_perf_log` DMA), clean read-only ext4 root remount on shutdown/reboot, and internal eMMC write guards.

## Prerequisites

1. **DJI Goggles 3 on retail build `35808` (`01.00.1500`) or `38460` (`01.00.1600`)** — all commands fail-closed on any other firmware build.
2. **[Toolya](https://github.com/grom-labs/toolya)** (for session root ADB and SELinux permissive on stock during initial setup).
3. **Python 3.12+**, **`adb`**, and **Zig 0.15.2+** (used to cross-compile the small static AArch64 C helpers, ARM64 kernel shims, and boot proxy — no Linux VM or WSL needed).
4. A **microSD card (>= 8 GiB)** — can be partitioned & formatted directly inside the goggles via `second-sight format-sd --yes` (`NATARTOS` 64 MiB FAT32, `G3ROOT` ext4, `G3VIDEO` exFAT, `G3VENDOR` 512 MiB ext4 with stock vendor UUID).
5. *(Optional)* **[Natartos](https://github.com/grom-labs/natartos)** if you also want the goggles **More menu** launcher (`mod_sd_boot.so`) in addition to or instead of card-present auto-boot.

## Install

```sh
pip install -e .
```

## Workflow

> **Multiple goggles attached with colliding ADB serials?** Pass `--transport <transport_id>` (from `adb devices -l`) to any device-facing command (`extract`, `capture-init`, `detect-sd`, `format-sd`, `provision-sd`, `install-launcher`, `install-autoboot`, `uninstall-autoboot`). `capture-init` also matches post-reboot devices by product `e3t_zv902`.

### 0. (Optional) Start the ADB watcher in a separate terminal

Because stock ADB does not survive reboots, run the passive USB watcher in another terminal while working:

```sh
second-sight watch-adb --toolya /path/to/toolya
```

It ignores SD OS boots (`G3SDADB`) and runs `toolya adb --yes --no-telemetry` automatically whenever stock goggles reappear without ADB.

### 1. Extract stock inputs from your goggles (read-only)

With root ADB + SELinux permissive (`toolya selinux permissive --yes`) active on stock build `35808` or `38460`:

```sh
second-sight extract --out work/extracted
```

### 2. Capture the 576 KiB pre-free `.init` section (one-shot reboot)

> **Important:** Disconnect / power off any aircraft first, and ensure battery is at least 25%.

```sh
second-sight capture-init --out work/extracted --toolya /path/to/toolya --zig /path/to/zig
```

This stages a self-cleaning hardlink pad in `/data/remote_cache` (delaying `free_initmem()` to ~27s), ensures `dji.system_service=1` is set in `/vendor/build.prop`, and temporarily installs a clean-room Zig-compiled one-shot capture helper (read-only on `/dev/mem`, zero kernel memory writes, SELinux stays Enforcing) via a verified passthrough `/vendor/lib64/gps.default.so` proxy (always backing up and verifying the factory library at `/vendor/lib64/gps.default.stock.so` first). On reboot, the helper dumps physical `0xEE0000..0xF6FFFF` (576 KiB) to `/blackbox/g3_initcap.bin`, wakes the USB gadget (`otg_state=1`), and the host pulls and SHA-256 verifies `.init.text`, deletes the temporary `/blackbox` files, and restores `/vendor` byte-exact (`ro`). It never modifies `/system`.

On builds where a running vendor service holds a writable private mapping of a `/vendor` library (seen on 38460), `capture-init` briefly stops `dji_sys` while remounting `/vendor` read-only and restarts it during restore, so the final mount is verified read-only without a reboot.

If interrupted mid-capture, restore all `/vendor` files byte-exact at any time with:

```sh
second-sight capture-init --restore-only work/extracted/capture_restore.json
```

### 3. Partition & format a blank SD card (or detect an existing one)

With a blank microSD card inserted in the goggles (strictly targets the external SD controller, never touches internal eMMC):

```sh
second-sight format-sd --yes
```

Or inspect an already-partitioned card to print its `G3ROOT` UUID:

```sh
second-sight detect-sd
```

### 4. Build the SD OS bundle (100% offline)

```sh
second-sight build \
  --extracted work/extracted \
  --root-uuid <YOUR-G3ROOT-UUID> \
  --out work/sd-os-bundle \
  --zig /path/to/zig
```

*(Pass `--splash stock` to keep the stock boot splash or `--splash /path/to/image.png` for a custom 1920×1080 boot splash; pass `--natartos /path/to/natartos` as well if you want to build the optional Natartos More-menu launcher.)*

### 5. Provision the SD card and install card-present auto-boot

```sh
second-sight provision-sd work/sd-os-bundle --zig /path/to/zig
second-sight install-autoboot work/sd-os-bundle --zig /path/to/zig
```

**Everyday use (no laptop / no ADB required):**
- **SD card inserted** → goggles automatically boot into the SD OS after a ~3s grace window.
- **Press or hold the Back button once the stock wallpaper appears** (during the ~3s grace window before the screen goes dark for `kexec`; holding only during the early splash screen is too early) → cancels auto-boot and stays on 100% stock Enforcing.
- **Booted without the SD card** (always power off before removing or inserting the SD card; never hot-unplug while SD OS is running) → stays on 100% stock Enforcing.
- **Remove completely at any time:** `second-sight uninstall-autoboot` (restores factory `/vendor/lib64/gps.default.so` byte-exact).

*(Optional Natartos menu launcher instead of auto-boot: `second-sight install-launcher work/sd-os-bundle/natartos-launcher`, then select **Arm SD OS boot → Boot SD OS** in the Natartos More menu.)*

## Verification status

Validated live on G3 `e3t_zv902` builds `35808` (`01.00.1500`) and `38460` (`01.00.1600`) across Windows and Linux (proprietary stock inputs kept local, not committed):
- **Stock extraction & `capture-init`:** 30,068,736-byte warm kernel, kallsyms, stock file pins, and one-shot 576 KiB pre-free `.init` capture verified; `/vendor` restored byte-exact (`ro`) with `dji_sys` stop/restart fallback when `/vendor` remount hits `EBUSY`.
- **SD OS runtime parity (live-verified on `38460`):** `cold_state_rules.json` restores `zram.num_devices=1` so `zram0` is created natively at boot, `sd_boot_init.sh` brings up the stock 150 MiB lz4 swap (priority 100, swappiness 100), triggers `/proc/deferred_initcalls` (+576 KiB `free_initmem` and `/sys/kernel/debug/clk/clk_summary`), increments `poweron_count`/`persist.sys.boot_index`, applies stock RT/debug sysctls, pins `fr_processor[0/1]` to CPU 1, and caps `sys_perf_monitor` to 10% CPU in `/dev/cpuctl/sys_perf`. `sdsvc.x` ports stock VM watermarks (`extra_free_kbytes=61440`, `min_free_kbytes=12288`, `overcommit_memory=1`, `dirty_background_ratio=5`), ICC `/proc/driver/icc` handshake writes, and non-`oneshot` `dji_glasses`. The SD kernel also passes `kmemleak=off`, skips DJI's hardcoded 12 MiB `crashkernel` fallback (+12 MiB DMA32 RAM), restricts `/dev/unrd` to SD-backed regular files under `/cali/unrd/` (stopping `dji_config_store`'s 50 Hz AGPS error loop and restoring `cali_raw2` diopter/proximity calibration, with clean `filp_close` in `sd_root_shutdown`), and overlays `/system/etc/blackbox.json` so `spc_manager` measures `/blackbox` and `/data` directory trees (`type=0`) instead of the shared `G3ROOT` partition.

## Safety boundaries

- Never modifies `/system`, boot partitions, modem firmware, or `brload`/`fastboot`.
- The incoming SD OS disables internal eMMC (`dwmmc0@f9300000`) in the device tree and clears the eMMC tuning-save callback in the kernel.
- All stock inputs, instruction witnesses, and staged payloads are SHA-256 verified fail-closed.
