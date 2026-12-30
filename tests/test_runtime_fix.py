"""Host tests for the G3 SD OS stock-runtime parity fixes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

from g3_sd_os.constants import PROFILE_35808, PROFILE_38460

REPO = Path(__file__).resolve().parents[1]
PKG = REPO / "g3_sd_os"
SCRIPTS = PKG / "scripts"
BOOT_INIT = SCRIPTS / "sd_boot_init.sh"
VOLD_SETUP = SCRIPTS / "sd_android_vold.sh"
SHUTDOWN_ASM = PKG / "asm" / "sd_root_shutdown.S"
CLI_PY = PKG / "cli.py"
AUTOBOOT_WORKER = PKG / "c" / "autoboot_worker.c"
TINKERGLASS = SCRIPTS / "sd_tinkerglass_boot.sh"
STOCK_TRANSITION = SCRIPTS / "stock_transition.sh"
RULES = PKG / "cold_state_rules.json"

LOCAL_EXTRACTS = (
    ("35808", REPO / "work" / "bench-extract", PROFILE_35808),
    ("38460", REPO / "work" / "extracted-38460", PROFILE_38460),
)


def _executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@unittest.skipIf(os.name == "nt", "POSIX shell required for sd_boot_init.sh execution tests")
class G3BootInitScriptTests(unittest.TestCase):
    def _setup_root(self, base: Path) -> tuple[Path, Path, Path]:
        root = base / "root"
        zram = root / "sys/block/zram0"
        zram.mkdir(parents=True)
        for name in ("reset", "comp_algorithm", "disksize"):
            (zram / name).write_text("")
        (root / "proc/sys/vm").mkdir(parents=True)
        (root / "proc/sys/vm/swappiness").write_text("60\n")
        (root / "proc").mkdir(exist_ok=True)
        swaps = root / "proc/swaps"
        swaps.write_text("Filename Type Size Used Priority\n")
        (root / "proc/deferred_initcalls").write_text("")
        (root / "dev/block").mkdir(parents=True)
        (root / "dev/block/zram0").write_text("")
        writable = (
            "sys/kernel/debug/ion/stat-show-disable",
            "sys/kernel/debug/tracing/tracing_on",
            "sys/kernel/debug/sched_features",
            "sys/kernel/debug/memory_monitor_enable",
            "proc/sys/kernel/ftrace_enabled",
            "proc/cpuectlr_debug",
            "proc/sys/kernel/sched_rt_pull_count",
            "proc/sys/kernel/sched_rt_push_count",
            "proc/sys/kernel/pull_trylock_enable",
            "sys/power/pm_debug_messages",
            "sys/power/pm_freeze_timeout",
        )
        for rel in writable:
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")
        (root / "data").mkdir()
        fakebin = base / "bin"
        fakebin.mkdir()
        calls = base / "calls.log"
        _executable(
            fakebin / "mkswap",
            f"#!/bin/sh\necho \"mkswap $*\" >> '{calls}'\n",
        )
        _executable(
            fakebin / "swapon",
            f"#!/bin/sh\necho \"swapon $*\" >> '{calls}'\n"
            f"echo \"$3 partition 153596 0 100\" >> \"$G3_TEST_SWAPS\"\n",
        )
        return root, fakebin, calls

    def _run(self, root: Path, fakebin: Path, swaps: Path, *, limit_sys_perf: str = "0") -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.update(
            {
                "G3_BOOT_INIT_ROOT": str(root),
                "G3_BOOT_INIT_PATH": f"{fakebin}:/usr/bin:/bin",
                "G3_BOOT_INIT_LIMIT_SYS_PERF": limit_sys_perf,
                "G3_BOOT_INIT_TEST_SLEEP": "0",
                "G3_TEST_SWAPS": str(swaps),
            }
        )
        return subprocess.run(
            ["/bin/sh", str(BOOT_INIT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )

    def test_configures_stock_zram_swap_and_runtime_sysctls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root, fakebin, calls = self._setup_root(base)
            swaps = root / "proc/swaps"
            r = self._run(root, fakebin, swaps)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual((root / "sys/block/zram0/reset").read_text(), "1\n")
            self.assertEqual((root / "sys/block/zram0/comp_algorithm").read_text(), "lz4\n")
            self.assertEqual((root / "sys/block/zram0/disksize").read_text(), "150M\n")
            self.assertEqual((root / "proc/sys/vm/swappiness").read_text(), "100\n")
            call_text = calls.read_text()
            self.assertIn("mkswap", call_text)
            self.assertIn(str(root / "dev/block/zram0"), call_text)
            self.assertIn("swapon -p 100", call_text)
            self.assertEqual((root / "sys/kernel/debug/ion/stat-show-disable").read_text(), "1\n")
            self.assertEqual((root / "proc/sys/kernel/ftrace_enabled").read_text(), "0\n")
            self.assertEqual((root / "sys/kernel/debug/tracing/tracing_on").read_text(), "0\n")
            self.assertEqual((root / "sys/power/pm_freeze_timeout").read_text(), "5000\n")
            self.assertEqual((root / "sys/kernel/debug/sched_features").read_text(), "NO_RT_PUSH_IPI\n")
            self.assertEqual((root / "proc/sys/kernel/sched_rt_push_count").read_text(), "10\n")
            self.assertEqual((root / "proc/sys/kernel/pull_trylock_enable").read_text(), "1\n")
            self.assertEqual((root / "sys/kernel/debug/memory_monitor_enable").read_text(), "1\n")
            self.assertEqual((root / "blackbox/info/poweron_count").read_text(), "1\n")
            self.assertEqual((root / "blackbox/info/boot_index").read_text(), "1\n")
            log = (root / "data/sd_boot_init.log").read_text()
            self.assertIn("zram configured", log)
            self.assertIn("triggered deferred initcalls", log)

    def test_creates_zram_device_via_hot_add_when_kernel_has_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root, fakebin, calls = self._setup_root(base)
            for name in ("reset", "comp_algorithm", "disksize"):
                (root / "sys/block/zram0" / name).unlink()
            (root / "sys/block/zram0").rmdir()
            control = root / "sys/class/zram-control/hot_add"
            control.parent.mkdir(parents=True)
            control.write_text("0\n")
            _executable(
                fakebin / "cat",
                "#!/bin/sh\n"
                "for arg in \"$@\"; do\n"
                "  case \"$arg\" in\n"
                "    */sys/class/zram-control/hot_add)\n"
                "      root=${arg%/sys/class/zram-control/hot_add}\n"
                "      mkdir -p \"$root/sys/block/zram0\"\n"
                "      for f in reset comp_algorithm disksize; do : > \"$root/sys/block/zram0/$f\"; done\n"
                "      echo 0\n"
                "      exit 0\n"
                "      ;;\n"
                "  esac\n"
                "done\n"
                "exec /bin/cat \"$@\"\n",
            )
            swaps = root / "proc/swaps"
            r = self._run(root, fakebin, swaps)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual((root / "sys/block/zram0/disksize").read_text(), "150M\n")
            self.assertIn("zram configured", (root / "data/sd_boot_init.log").read_text())

    def test_caps_sys_perf_monitor_in_stock_cgroup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root, fakebin, calls = self._setup_root(base)
            swap_dir = root / "dev/cpuctl/sys_perf"
            swap_dir.mkdir(parents=True)
            for name in ("cpu.cfs_period_us", "cpu.cfs_quota_us", "cgroup.procs"):
                (swap_dir / name).write_text("")
            _executable(fakebin / "pidof", "#!/bin/sh\necho 4242\n")
            swaps = root / "proc/swaps"
            r = self._run(root, fakebin, swaps, limit_sys_perf="1")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual((swap_dir / "cpu.cfs_period_us").read_text(), "100000\n")
            self.assertEqual((swap_dir / "cpu.cfs_quota_us").read_text(), "10000\n")
            self.assertEqual((swap_dir / "cgroup.procs").read_text(), "4242\n")
            self.assertIn("capped to 10% CPU", (root / "data/sd_boot_init.log").read_text())

    def test_script_syntax(self) -> None:
        r = subprocess.run(["sh", "-n", str(BOOT_INIT)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class G3RuntimeStaticTests(unittest.TestCase):
    def test_cold_state_restores_zram_num_devices_default(self) -> None:
        doc = json.loads(RULES.read_text(encoding="utf-8"))
        self.assertEqual(doc["rule_count"], len(doc["rules"]))
        matches = [
            rule
            for rule in doc["rules"]
            if rule["symbol"] == "num_devices" and rule["field_offset"] == 0
        ]
        self.assertEqual(matches, [{"symbol": "num_devices", "field_offset": 0, "op": "u32", "value": 1}])

    def test_boot_init_configures_zram_before_deferred_initcalls(self) -> None:
        text = BOOT_INIT.read_text(encoding="utf-8")
        self.assertIn("swapon -p 100", text)
        self.assertIn("$R/proc/deferred_initcalls", text)
        self.assertLess(text.index("swapon -p 100"), text.index('cat "$R/proc/deferred_initcalls"'))

    def test_worker_restores_enforcing_on_failed_handoff(self) -> None:
        text = AUTOBOOT_WORKER.read_text(encoding="utf-8")
        for token in ("fork()", "waitpid", "restore_selinux_enforcing()"):
            self.assertIn(token, text)

    def test_tinkerglass_handoff_respects_running_supervisor(self) -> None:
        text = TINKERGLASS.read_text(encoding="utf-8")
        self.assertIn('[ "x$(/system/bin/getprop "init.svc.$svc")" = xrunning ] && exit 0', text)

    def test_stock_transition_waits_briefly_for_sdr_uart(self) -> None:
        text = STOCK_TRANSITION.read_text(encoding="utf-8")
        self.assertIn("for tick in 1 2 3 4 5 6 7 8; do", text)
        self.assertIn("sdr_uart_is_idle && return 0", text)
        self.assertIn("sdr_uart_is_running && break", text)

    def test_bootargs_disables_kmemleak(self) -> None:
        text = CLI_PY.read_text(encoding="utf-8")
        self.assertIn("kmemleak=off", text)

    def test_cold_state_zeroes_crashk_res(self) -> None:
        doc = json.loads(RULES.read_text(encoding="utf-8"))
        crashk_rules = [r for r in doc["rules"] if r["symbol"] == "crashk_res"]
        self.assertEqual(
            crashk_rules,
            [
                {"symbol": "crashk_res", "field_offset": 0, "op": "zero", "size": 16},
                {"symbol": "crashk_res", "field_offset": 40, "op": "zero", "size": 16},
            ],
        )

    def test_sd_vold_setup_wires_sd_unrd_backing_files(self) -> None:
        text = VOLD_SETUP.read_text(encoding="utf-8")
        for alias in ("cali_raw1", "cali_raw2", "factory_raw", "env"):
            self.assertIn(alias, text)
        self.assertIn('ln -s "/cali/unrd/$unrd_name.img" "$unrd_alias"', text)
        self.assertIn("dd if=/dev/zero of=\"$unrd_file\" bs=65536 count=16", text)

    def test_sd_root_shutdown_closes_open_unrd_handles(self) -> None:
        text = SHUTDOWN_ASM.read_text(encoding="utf-8")
        for token in ("sd_unrd_lock", "sd_unrd_procs", "call _mutex_lock", "call filp_close", "call _mutex_unlock"):
            self.assertIn(token, text)
        self.assertLess(text.index("call filp_close"), text.index("call reconfigure_super"))

    def test_boot_init_pins_fr_processor_and_increments_boot_index(self) -> None:
        text = BOOT_INIT.read_text(encoding="utf-8")
        self.assertIn("fr_processor", text)
        self.assertIn("taskset -ap 2", text)
        self.assertIn("poweron_count", text)
        self.assertIn("persist.sys.boot_index", text)

    def test_generate_sd_blackbox_json_switches_spc_manager_to_dir_mode(self) -> None:
        from hashlib import sha256
        from unittest.mock import patch

        from g3_sd_os.constants import STOCK_BLACKBOX_CONF_SHA256
        from g3_sd_os.initramfs import generate_sd_blackbox_json

        with tempfile.TemporaryDirectory() as td:
            ex = Path(td)
            self.assertIsNone(generate_sd_blackbox_json(ex, PROFILE_38460))

            sample = (
                '{"application":[{"module":"spc_manager","configuration":{"monitoring_list":[\n'
                '{"name": "blackbox",   "active": 1, "path": "/blackbox",        "type": 1, "threshold_mb": 4000, "rate_monitor": 1},\n'
                '{"name": "data",       "active": 1, "path": "/data",            "type": 1, "threshold_mb": 500,  "rate_monitor": 0}\n'
                "]}}]}\n"
            ).encode("utf-8")
            cfg = ex / "stock_configs" / "blackbox.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_bytes(sample)

            # Fail-closed when SHA-256 does not match stock blackbox.json
            with self.assertRaises(ValueError):
                generate_sd_blackbox_json(ex, PROFILE_38460)

            with patch("g3_sd_os.constants.STOCK_BLACKBOX_CONF_SHA256", sha256(sample).hexdigest()):
                patched = generate_sd_blackbox_json(ex, PROFILE_38460)
            self.assertIsNotNone(patched)
            parsed = json.loads(patched.decode("utf-8"))
            monitors = parsed["application"][0]["configuration"]["monitoring_list"]
            self.assertEqual([m["type"] for m in monitors], [0, 0])
            self.assertEqual(len(STOCK_BLACKBOX_CONF_SHA256), 64)

    def test_local_extracted_builds_patch_crashkernel_and_unrd(self) -> None:
        from g3_sd_os.kernel_build import (
            _patch_skip_default_crashkernel,
            _patch_unrd_regular_file,
        )
        from g3_sd_os.kallsyms import decode_kallsyms
        from g3_sd_os.constants import INIT_OFFSET, INIT_SIZE

        checked = 0
        for label, extracted, profile in LOCAL_EXTRACTS:
            kernel_path = extracted / "kernel_dump_full.img"
            init_path = extracted / "kernel_init.bin"
            if not kernel_path.is_file() or not init_path.is_file():
                continue
            checked += 1

            image = bytearray(kernel_path.read_bytes())
            image[INIT_OFFSET:INIT_OFFSET + INIT_SIZE] = init_path.read_bytes()
            symbols = decode_kallsyms(image, profile)

            ck = _patch_skip_default_crashkernel(image, symbols)
            self.assertEqual(ck["reclaimed_bytes"], 12 * 1024 * 1024, label)
            unrd = _patch_unrd_regular_file(image, symbols)
            self.assertEqual(unrd["before"], "1f184071", label)
            self.assertEqual(unrd["after"], "1f204071", label)

        if checked == 0:
            self.skipTest("No local extracted stock artifacts present under work/")

    def test_local_extracted_builds_restore_zram_and_generate_parity_rc(self) -> None:
        from struct import unpack_from

        from g3_sd_os.cold_state import apply_cold_state
        from g3_sd_os.initramfs import _read_sections, generate_sd_init_rc
        from g3_sd_os.kallsyms import decode_kallsyms

        checked = 0
        for label, extracted, profile in LOCAL_EXTRACTS:
            kernel_path = extracted / "kernel_dump_full.img"
            if not kernel_path.is_file():
                continue
            checked += 1

            image = kernel_path.read_bytes()
            symbols = decode_kallsyms(image, profile)
            offset = symbols.offset("num_devices")
            self.assertEqual(unpack_from("<I", image, offset)[0], 0, f"{label} warm num_devices")
            patched = bytearray(image)
            apply_cold_state(patched, symbols)
            self.assertEqual(unpack_from("<I", patched, offset)[0], 1, f"{label} cold num_devices")

            sections = _read_sections(generate_sd_init_rc(extracted, profile))
            self.assertIn(
                "service sd_tinkerglass_boot /system/bin/sh /cache/sd_tinkerglass_boot.sh", sections
            )
            self.assertIn("service sd_boot_init /system/bin/sh /cache/sd_boot_init.sh", sections)
            self.assertIn("start sd_boot_init", sections["on post-fs-data"])
            self.assertEqual(
                sections["service dji_glasses /system/bin/dji_glasses -g -f"],
                ["disabled", "user root"],
            )
            self.assertIn(
                "symlink /sys/devices/platform/soc/soc:cam_clk_domain/camfreq /dev/camfreq",
                sections["on early-init"],
            )
            init = sections["on init"]
            self.assertIn("write /proc/sys/kernel/panic_on_oops 1", init)
            self.assertIn("write /proc/sys/vm/mmap_min_addr 32768", init)
            self.assertIn("mount pstore pstore /sys/fs/pstore nodev noexec nosuid", init)
            late_fs = sections["on late-fs"]
            self.assertIn("write /proc/sys/vm/extra_free_kbytes 61440", late_fs)
            self.assertIn("write /proc/sys/vm/min_free_kbytes 12288", late_fs)
            boot = sections["on boot"]
            self.assertIn("write /proc/sys/vm/overcommit_memory 1", boot)
            self.assertIn("write /proc/sys/vm/dirty_background_ratio 5", boot)
            self.assertIn('write /proc/driver/icc "send 3.0"', boot)
            self.assertIn('write /proc/driver/icc "log info"', boot)
            self.assertIn("setprop usb.init 1", boot)
            self.assertIn("setprop ro.vendor.gnsschip marlin3lite", boot)

        if checked == 0:
            self.skipTest("No local extracted stock artifacts present under work/")


if __name__ == "__main__":
    unittest.main()
