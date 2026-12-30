"""Per-build profile, template rendering, and ADB device-selection tests."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from g3_sd_os.constants import (
    BUILD_PROFILES,
    KERNEL_IMAGE_SIZE,
    PROFILE_35808,
    PROFILE_38460,
    detect_kernel_profile,
    profile_for_build,
    profile_for_release,
    render_profile_script,
)
from g3_sd_os.extract import (
    AmbiguousAdbTargetError,
    adb_cmd,
    find_target_transport,
    list_adb_devices,
)


REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "g3_sd_os" / "scripts"


def _fake_adb_result(stdout: str, returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["adb", "devices", "-l"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


class ProfileTests(unittest.TestCase):
    def test_supported_profiles_cover_both_retail_builds(self) -> None:
        self.assertEqual(set(BUILD_PROFILES), {"35808", "38460"})
        self.assertEqual(profile_for_build("35808"), PROFILE_35808)
        self.assertEqual(profile_for_build("38460"), PROFILE_38460)
        self.assertEqual(profile_for_build("38460").firmware_version, "01.00.1600")
        self.assertEqual(profile_for_build("38460").subtree_name, ".g3-android-38460")
        self.assertEqual(PROFILE_38460.extra_root_services, ("interconnect_service",))
        self.assertEqual(PROFILE_38460.extra_product_properties, ("dji.interconnect_service",))

    def test_unknown_build_and_release_fail_closed(self) -> None:
        with self.assertRaises(RuntimeError):
            profile_for_build("99999")
        with self.assertRaises(ValueError):
            profile_for_release("5.4.123-unknown")

    def test_detect_kernel_profile_from_release_banner(self) -> None:
        for profile in (PROFILE_35808, PROFILE_38460):
            image = bytearray(KERNEL_IMAGE_SIZE)
            banner = f"Linux version {profile.kernel_release} ".encode("ascii")
            image[1024:1024 + len(banner)] = banner
            self.assertEqual(detect_kernel_profile(image), profile)
        unknown = bytearray(KERNEL_IMAGE_SIZE)
        unknown[1024:1024 + 20] = b"Linux version 9.99.0 "
        with self.assertRaises(ValueError):
            detect_kernel_profile(unknown)

    def test_cold_state_rules_list_both_releases(self) -> None:
        doc = json.loads((REPO / "g3_sd_os" / "cold_state_rules.json").read_text(encoding="utf-8"))
        self.assertEqual(
            set(doc["supported_releases"]),
            {PROFILE_35808.kernel_release, PROFILE_38460.kernel_release},
        )

    def test_profile_scripts_render_fail_closed_values(self) -> None:
        for name in ("autoboot.sh", "natartos_run.sh", "stock_transition.sh", "stage_sd_android.sh"):
            for profile in (PROFILE_35808, PROFILE_38460):
                rendered = render_profile_script(name, profile).decode("ascii")
                self.assertNotIn("@EXPECTED_", rendered)
                self.assertIn(profile.build_incremental, rendered)
                if name in ("autoboot.sh", "natartos_run.sh"):
                    self.assertIn(profile.kernel_release, rendered)
                if name == "stock_transition.sh":
                    self.assertIn(profile.spi_slave_mic_ko_sha256, rendered)

    def test_bootstrap_and_shutdown_subtree_templates_match_profile_names(self) -> None:
        template = b".g3-android-BUILD"
        bootstrap = (SCRIPTS / "sd_android_bootstrap.sh").read_bytes()
        self.assertEqual(bootstrap.count(template), 4)
        shutdown_asm = (REPO / "g3_sd_os" / "asm" / "sd_root_shutdown.S").read_text(encoding="utf-8")
        self.assertIn('.asciz ".g3-android-BUILD"', shutdown_asm)
        for profile in (PROFILE_35808, PROFILE_38460):
            self.assertEqual(len(profile.subtree_name.encode("ascii")), len(template))


class AdbSelectionTests(unittest.TestCase):
    def test_adb_cmd_prefers_transport_over_duplicate_serial(self) -> None:
        self.assertEqual(adb_cmd("adb", None, 27), ["adb", "-t", "27"])
        self.assertEqual(adb_cmd("adb", "SERIAL", None), ["adb", "-s", "SERIAL"])
        self.assertEqual(adb_cmd("adb"), ["adb"])
        self.assertEqual(adb_cmd("adb", None, ""), ["adb"])
        self.assertEqual(adb_cmd("adb", "SERIAL", ""), ["adb", "-s", "SERIAL"])
        self.assertEqual(adb_cmd("adb", "SERIAL", 27), ["adb", "-t", "27"])

    def test_list_and_find_product_transport_with_colliding_serials(self) -> None:
        stdout = (
            "* daemon not running; starting now at tcp:5037\n"
            "* daemon started successfully\n"
            "List of devices attached\n"
            "SAME device usb:3-1 product:e3t_zv300 model:N3 device:e3t_zv300 transport_id:7\n"
            "SAME device usb:3-2 product:e3t_zv902 model:G3 device:e3t_zv902 transport_id:9\n"
            "\n"
        )
        with patch("g3_sd_os.extract.subprocess.run", return_value=_fake_adb_result(stdout)):
            devices = list_adb_devices("adb")
            self.assertEqual(len(devices), 2)
            self.assertEqual(find_target_transport("adb", "e3t_zv902"), "9")
            self.assertEqual(find_target_transport("adb", "e3t_zv300"), "7")
            self.assertIsNone(find_target_transport("adb", "e3t_unknown"))

    def test_find_target_transport_rejects_ambiguous_target(self) -> None:
        stdout = (
            "List of devices attached\n"
            "A device product:e3t_zv902 transport_id:1\n"
            "B device product:e3t_zv902 transport_id:2\n"
        )
        with patch("g3_sd_os.extract.subprocess.run", return_value=_fake_adb_result(stdout)):
            with self.assertRaises(AmbiguousAdbTargetError):
                find_target_transport("adb", "e3t_zv902")


if __name__ == "__main__":
    unittest.main()
