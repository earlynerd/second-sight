"""Supported retail build verification pins and layout constants (35808 / 01.00.1500 and 38460 / 01.00.1600).

This module contains only hashes, memory-layout constants, and stock file paths
used to fail-closed when verifying files extracted from the user's own goggles.
No proprietary DJI binaries or file contents are stored in this repository.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


G3_PRODUCT = "e3t_zv902"

# Shared kernel/hardware layout constants across supported retail builds (35808, 38460)
KERNEL_VERSION_PREFIX = "#4 SMP PREEMPT_RT "
PAGE_SIZE = 4096
KERNEL_PHYS_START = 0x00080000
KERNEL_IMAGE_SIZE = 30_068_736  # 0x1CAD000
INIT_OFFSET = 0x00E60000
INIT_PHYS_START = KERNEL_PHYS_START + INIT_OFFSET  # 0x00EE0000
INIT_SIZE = 0x00090000  # 576 KiB (144 pages)
INIT_TEXT_SIZE = 0x00036A1C  # _sinittext (0xe60000) .. _einittext (0xe96a1c)

# Retail kexec load window
KEXEC_MEM_MIN = "0x5000000"
KEXEC_MEM_MAX = "0x1dffffff"

# Hardware DT paths
DT_EMMC = "/soc/ahb@f0000000/dwmmc0@f9300000"
DT_SD = "/soc/ahb@f0000000/dwsd0@f9304000"
DT_VISUB = "/soc/scmi/protocol@11/vi_mctf_sub"
DT_CAMERA = "/soc/cam_loader"

# Reserved ramoops layout
RAMOOPS_ADDRESS = 0x3B900000
RAMOOPS_SIZE = 0x100000

# Shared stock hashes identical across builds 35808 (01.00.1500) and 38460 (01.00.1600)
STOCK_INIT_BIN_SHA256 = "34ef4e4241b054e1f083e32265d7a5a4ec32c8aeed9297dc692c5bac883013bb"
STOCK_GPS_HAL_SHA256 = "57a7043d91e83775ac792c641e122f5cfc61703ce01225d068bc6d34dda79cfe"
NATARTOS_GPS_PROXY_SHA256 = "64766260b132c66bfabacede76e7829a74d2c2b4ccafac9484ecf68ad96ef490"
STOCK_LOGO_SHA256 = "f97c84296cbff116ffea5ce8235460f4f44be7a20b58e68ed34f2a1dd37f06d6"
STOCK_VENDOR_UUID = "57f8f4bc-abf4-655f-bf67-946fc0f9f25b"
STOCK_EARLY_MOUNT_RC_SHA256 = "4b5346a79275137284d74718a9131e780c0d5dc04e17e8b096eeeb08fd6a1c4e"
STOCK_FSTAB_E3T_SHA256 = "757ce6df4cf1b6cb55e167b244c91016bec699ba0c077452d263ffa8e754ba7e"
STOCK_MEDIA_STORAGE_CONF_SHA256 = "4c43620bcf1b32832ce7c59a4eaa2e914e6e073c8e9edb14d7e9935460e9d709"
STOCK_BLACKBOX_CONF_SHA256 = "08a1b9c5b97e82716bedb809fc8128ce7125b33e0cedef5a65d5efd0244b167a"

# Stock /dev/unrd raw partition aliases backed by regular SD files on SD OS
SD_UNRD_PARTITIONS = ("cali_raw1", "cali_raw2", "factory_raw", "env")

# Stock Iris display firmware hashes (identical across 35808 and 38460)
STOCK_IRIS_FIRMWARE_SHA256 = {
    "iris6.fw": "a5a14e1fc1f9fd01f16e4c93bdabfe1fe9faac8921e5c823d728418145c3d858",
    "p11_iris6_ccf1b.fw": "2c3328904409f90765f0ea8fed4af3956f6b170647e19873112b4f1119afd6fb",
    "p11_iris6_ccf2b.fw": "2f67c4ec82d27c6b8700b235831b911074ef91000263ad8b8cb469ecd91b4f2e",
    "p11_iris6_ccf3b.fw": "85833ca56484c91f2539bb3d38b683d4fd4f3ebb2dc2cad149610e021e3495a7",
}

# Stock /system/etc/init/*.rc files (all 19 identical across 35808 and 38460)
STOCK_SYSTEM_INIT_FILES = {
    "logd.rc": "6d3fe9cb8cab00efe90645e9864d852e23c440ba4f0ba79b37d4886a80356db2",
    "servicemanager.rc": "044ab296b26ea962354c1f904ecffe49960f757f7d0c20c24c0426d8003ae4a2",
    "dji_glasses.rc": "0816e36e19ce10fec01efe0fb4cf3994f7b9307943ffd86d760d0349f200a181",
    "dji_media_server.rc": "d0a4209335fdb18769c9a49e0e28369a1db552694427376ec89e601083698ad2",
    "dji_system.rc": "f29b665b6c7bb1246ddeea31b7544421b254a0fa02764a82f96acc758dd5408c",
    "dji_media_player.rc": "013e038378d9adb07b0107f5fc361c4a331e64b50ed34331144b76d6142a7a97",
    "dji_camera3.rc": "d416babd88029a760480efab9ab2d6fa25ebeb5b21b439bf397d1a9b6d9ebd06",
    "dji_arhome.rc": "6f7f294385d1cabfbba5f00fc01d4e870ce93f89511e7d7a66948e125ceb2ffb",
    "init.e3t.rc": "27a78ffe3a4d7e9ef6c6327fd1f3467d00594dd5a1f04e09a5c97bb626e9eee0",
    "dji_audio.rc": "5630f9d9526c4af7cbfa90e0d99091425320973fdb5fa26fe87b31f34c844ae4",
    "dji_blackbox.rc": "86215558f9ac25810996b0d34f3f387c07d7ec0ef1ed3abb40fe11974d44f17e",
    "dji_charger.rc": "b3d6ee343712eb82893bbb94aab011932144b802af46af3e0a06748089bcc845",
    "cam_log_dump.rc": "e8e38f012702b01f38f009831becd39e31ca7c2a965860addef99cd98e59b197",
    "tombstoned.rc": "1224a6de9b2708d606d21ad52d61df0b03925252f09d983b5889940456e95f67",
    "android.hardware.configstore@1.1-service.rc": "479e8182b470ac2901414a0d27e4c3d3b7f9fc1afdbe80bc17db45feeab7d042",
    "dji_agent.rc": "ef1c923cee2d49bc82fb7306279daf1907c48848caa3bcee2ff39a5fdbc4be2c",
    "dji_ftpd.rc": "98e13b2123ba55deed4dc65c634f1b985240cfd15592f0891f6059972d7cad07",
    "vold.rc": "7be60d01709d6fd2fe6349d6b6af41c04608d81a982195d7f5febdc310d36f11",
    "init.log.rc": "11fc2d6d845736c84d050be875677a75dd7af140c472792a572c81984cf5ab45",
}

# Stock kernel modules loaded by sdsvc.x (hashed on device during extract and verified in initramfs)
STOCK_MODULES = (
    "icc_chnl", "camecg_drv", "ask_dsp_pm", "ask_dsp_driver", "vc_encoder_pm_jpeg",
    "codec_pm", "codec_h265e_e3t", "codec_cdma_e3t", "codec_r2t_e3t", "codec_h264e_e3t",
    "vc_encoder", "vc_decoder", "dji_wl", "snd-soc-simple-card-utils", "snd-soc-simple-card",
    "designware_i2s", "snd-soc-dji-dummy-codec", "snd-hwdep", "snd-rawmidi", "snd-usbmidi-lib",
    "cfg80211", "ecc", "ecdh_generic", "bluetooth", "hci_uart", "spi-nrf52810-rx",
    "spi-slave-nrf52810-rx", "snd-usb-audio",
)

STOCK_MODULE_OPTIONS = {
    "vc_encoder_pm_jpeg": "enable_auto_suspend=1 platform=e3t",
    "codec_h265e_e3t": "enable_auto_suspend=1",
    "codec_cdma_e3t": "enable_auto_suspend=1",
    "codec_r2t_e3t": "enable_auto_suspend=1",
    "codec_h264e_e3t": "enable_auto_suspend=1",
    "vc_decoder": "platform=e3t",
}


@dataclass(frozen=True)
class BuildProfile:
    """Fail-closed per-build verification pins for a supported retail firmware release."""

    build_incremental: str
    firmware_version: str
    kernel_release: str
    kallsyms_relative_base_at: int
    kallsyms_symbol_count: int
    system_map_sha256: str
    init_text_sha256: str
    stock_fdt_normalized_sha256: str
    stock_vendor_build_prop_sha256: str
    stock_init_rc_sha256: str
    product_config_sha256: str
    dji_json_sha256: str
    spi_slave_mic_ko_sha256: str
    mctf_context_address: int
    extra_root_services: tuple[str, ...] = ()
    extra_product_properties: tuple[str, ...] = ()
    symbol_aliases: dict[str, str] = field(default_factory=dict)

    @property
    def subtree_name(self) -> str:
        return f".g3-android-{self.build_incremental}"

    @property
    def subtree_path(self) -> str:
        return f"/{self.subtree_name}"

    @property
    def stock_root_files(self) -> dict[str, tuple[str, str]]:
        return {
            "stock_init.rc": ("/init.rc", self.stock_init_rc_sha256),
            "stock_init.devtmpfs.rc": (
                "/init.devtmpfs.rc",
                "440ada40e1fdd6385601b533f755790e0845ca49289cb6b459c787d78d0a0b42",
            ),
            "stock_init.environ.rc": (
                "/init.environ.rc",
                "3ea9d09508e10ae4b0172302d4ad4554c786cc6ee7351f4c06fa2db73a80c7c7",
            ),
        }

    @property
    def stock_config_files(self) -> dict[str, tuple[str, str]]:
        return {
            "product_config.sh": ("/system/bin/product_config.sh", self.product_config_sha256),
            "dji.json": ("/system/etc/dji.json", self.dji_json_sha256),
            "fstab.e3t": ("/vendor/etc/fstab.e3t", STOCK_FSTAB_E3T_SHA256),
            "media_storage_conf.json": ("/system/etc/media_storage_conf.json", STOCK_MEDIA_STORAGE_CONF_SHA256),
            "blackbox.json": ("/system/etc/blackbox.json", STOCK_BLACKBOX_CONF_SHA256),
        }


PROFILE_35808 = BuildProfile(
    build_incremental="35808",
    firmware_version="01.00.1500",
    kernel_release="5.4.123-rt59-g9f5c230d0af7-ab35808",
    kallsyms_relative_base_at=0xB64528,
    kallsyms_symbol_count=86569,
    system_map_sha256="a53f5d10b8807080ec1aceed7d1fa5f564125ba615f3b3bd7ff3ad7236133bde",
    init_text_sha256="53ace1085e18ef99ffba268dd0b4025ce18fa041ae6c51af29ff0758802206b5",
    stock_fdt_normalized_sha256="28e23c1b89ffd3eee25d56897af887110e527c4290d2b72db81c1d9965ab69e1",
    stock_vendor_build_prop_sha256="b7872c2f162acd1f13bf51193fa62bbadb2f378e3de631abd041389e0baf3170",
    stock_init_rc_sha256="c16011d67fb9c3db36f70e97b919a23ca333c26083f49567f89088c92d86f2b3",
    product_config_sha256="00de97f581aecf7b2b7c7442598a0fbc0582495d32ee2590966dd0a543e47c5b",
    dji_json_sha256="3d2858884dfb10e2d3d1f7af6b85f9204efb5ca7f8b6c819c4bdd85277eded95",
    spi_slave_mic_ko_sha256="628d5f0b2ac7ce2d385710e416388b992073c90b92a7b63525c78714c356d2e2",
    mctf_context_address=0xFFFFFFC01185AD68,
)

PROFILE_38460 = BuildProfile(
    build_incremental="38460",
    firmware_version="01.00.1600",
    kernel_release="5.4.123-rt59-g4d0cc6697013-ab38460",
    kallsyms_relative_base_at=0xB64DA0,
    kallsyms_symbol_count=86567,
    system_map_sha256="4283bdd5a364a82a55b0cb30fe57aee22eb40f0c213845f2721d19a69dd7873d",
    init_text_sha256="1cd4095069eecacf5ca7c2ce2625bf56a9328e438f04e040a403e0a35c5595f9",
    stock_fdt_normalized_sha256="066d6fd62aa2324cdcdd5b790bd15cda7d3a8a0f575474a3050ef16b8a4d6c94",
    stock_vendor_build_prop_sha256="ec214126d43eb01cbf921dd7503adce5a806d1b9ba96843ab7f4ff23bd9411c7",
    stock_init_rc_sha256="361ca689145b1d7e851c4c35249f47a70a153ea11e4dc68464eef22000ac95c2",
    product_config_sha256="7e0547e7463dc228e77808d774342092ce7dff13dcd393517c74b80accaacc7a",
    dji_json_sha256="61132b7c2f35a86146bc2a3e0b7158446e7101d74bf6bf24abbfb4d463d7493a",
    spi_slave_mic_ko_sha256="7eee4cbe08739908418ac6c72553ad393c37764e558d8bf2435665b14dbce7ec",
    mctf_context_address=0xFFFFFFC01185AD68,
    extra_root_services=("interconnect_service",),
    extra_product_properties=("dji.interconnect_service",),
    symbol_aliases={"panel_num.49616": "panel_num.49632", "first.49692": "first.49708"},
)

BUILD_PROFILES: dict[str, BuildProfile] = {
    PROFILE_35808.build_incremental: PROFILE_35808,
    PROFILE_38460.build_incremental: PROFILE_38460,
}

SUPPORTED_BUILDS_DESC = ", ".join(
    f"{p.build_incremental} ({p.firmware_version})" for p in BUILD_PROFILES.values()
)


def profile_for_build(build: str) -> BuildProfile:
    """Look up a supported BuildProfile by ro.build.version.incremental (fail-closed)."""
    profile = BUILD_PROFILES.get(build)
    if profile is None:
        raise RuntimeError(
            f"Unsupported goggles build: ro.build.version.incremental={build!r} "
            f"(supported retail builds: {SUPPORTED_BUILDS_DESC})"
        )
    return profile


def profile_for_release(release: str) -> BuildProfile:
    """Look up a supported BuildProfile by Linux kernel release string (fail-closed)."""
    for profile in BUILD_PROFILES.values():
        if profile.kernel_release == release:
            return profile
    raise ValueError(
        f"Unsupported kernel release: {release!r} "
        f"(supported: {', '.join(p.kernel_release for p in BUILD_PROFILES.values())})"
    )


def detect_kernel_profile(image: bytes | bytearray) -> BuildProfile:
    """Identify the supported BuildProfile from the Linux version banner in a kernel dump."""
    matches = [
        p for p in BUILD_PROFILES.values()
        if f"Linux version {p.kernel_release} ".encode("ascii") in image
    ]
    if len(matches) != 1:
        raise ValueError(
            f"Kernel dump does not match a unique supported retail release "
            f"({', '.join(p.kernel_release for p in BUILD_PROFILES.values())})"
        )
    return matches[0]


SCRIPTS_DIR = Path(__file__).with_name("scripts")


def render_profile_script(name: str, profile: BuildProfile) -> bytes:
    """Render a shell template under scripts/ with profile-specific verification values."""
    text = (SCRIPTS_DIR / name).read_text(encoding="utf-8").replace("\r\n", "\n")
    replacements = {
        "@EXPECTED_BUILD@": profile.build_incremental,
        "@EXPECTED_RELEASE@": profile.kernel_release,
        "@EXPECTED_MIC_SHA256@": profile.spi_slave_mic_ko_sha256,
    }
    for token, value in replacements.items():
        text = text.replace(token, value)
    if "@EXPECTED_" in text:
        raise ValueError(f"Unrendered profile placeholder in {name}")
    return text.encode("utf-8")


# Backward-compatible aliases (build 35808 defaults)
BUILD_INCREMENTAL = PROFILE_35808.build_incremental
FIRMWARE_VERSION = PROFILE_35808.firmware_version
KERNEL_RELEASE = PROFILE_35808.kernel_release
STOCK_SYSTEM_MAP_SHA256 = PROFILE_35808.system_map_sha256
STOCK_INIT_TEXT_SHA256 = PROFILE_35808.init_text_sha256
STOCK_FDT_SHA256 = "53f3a56ee0846ce0beaa56edd267f0030723ff1f603e8bd41eb500ad1b3dae64"
STOCK_VENDOR_BUILD_PROP_SHA256 = PROFILE_35808.stock_vendor_build_prop_sha256
STOCK_ROOT_FILES = PROFILE_35808.stock_root_files
STOCK_CONFIG_FILES = PROFILE_35808.stock_config_files

# Upstream Alpine AArch64 initramfs (supplies open-source BusyBox + musl for initramfs)
ALPINE_INITRAMFS_URL = "https://dl-cdn.alpinelinux.org/alpine/v3.21/releases/aarch64/netboot/initramfs-virt"
