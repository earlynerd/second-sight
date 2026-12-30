"""Generate SD Android init/storage configs and pack rootfs.cpio.gz cleanly."""

from __future__ import annotations

import gzip
from hashlib import sha256
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.request import urlopen

from .constants import (
    ALPINE_INITRAMFS_URL,
    BuildProfile,
    PROFILE_35808,
    STOCK_BLACKBOX_CONF_SHA256,
    STOCK_INIT_BIN_SHA256,
    STOCK_IRIS_FIRMWARE_SHA256,
    STOCK_MODULE_OPTIONS,
    STOCK_MODULES,
    STOCK_SYSTEM_INIT_FILES,
    STOCK_VENDOR_UUID,
)
from .splash import load_splash_logo
from .zig_tools import compile_static_aarch64


SCRIPTS_DIR = Path(__file__).with_name("scripts")
C_DIR = Path(__file__).with_name("c")

PROFILE_NAME = "sdsvc.x"
MEDIA_SOURCE = "/dev/block/by-name/media"
MEDIA_TARGET = "/mnt/media_rw/emulated"
DVR_PATH = "/mnt/media_rw/sdcard0"
STORAGE_CONFIG = "/system/etc/media_storage_conf.json"
BLACKBOX_CONFIG = "/system/etc/blackbox.json"

EXCLUDED_SERVICES = {"dji_upgrade", "dji_sec", "dji_amt"}
EXCLUDED_PROPERTIES = {"dji.upgrade_service", "dji.sec_service", "dji.amt_service"}

BASE_SERVICE_FILES = (
    "logd.rc",
    "servicemanager.rc",
    "dji_glasses.rc",
    "dji_media_server.rc",
    "dji_system.rc",
    "dji_media_player.rc",
    "dji_camera3.rc",
    "dji_arhome.rc",
)

INTEGRATION_SERVICE_SOURCES = {
    "dji_audio.rc": {"dji_audio"},
    "dji_blackbox.rc": {"dji_blackbox_v2"},
    "dji_charger.rc": {"dji_charger"},
    "cam_log_dump.rc": {"cam_logcat"},
    "tombstoned.rc": {"tombstoned"},
    "android.hardware.configstore@1.1-service.rc": {"vendor.configstore-hal"},
    "dji_agent.rc": {"dji_agent"},
    "dji_ftpd.rc": {"dji_ftpd"},
    "vold.rc": {"vold"},
    "init.log.rc": {"kernel_log", "system_log", "upgrade_log"},
    "init.e3t.rc": {"sys_perf_log"},
}

ROOT_SERVICES = {
    "dji_config_store",
    "dji_network",
    "dji_sw_uav",
    "dji_wlm",
    "dji_gfsk_agent",
    "netd",
    "coredump_monitor",
    "dji_sdrs_agent",
    "console",
}

PRODUCT_PROPERTIES = {
    "dji.config_store",
    "dji.blackbox_service_v2",
    "dji.system_service",
    "dji.media_player",
    "dji.glasses_service",
    "dji.media_server",
    "dji.audio_service",
    "dji.wlm_service",
    "dji.gfsk_agent_service",
    "dji.dsp_service",
    "dji.camera_service",
    "dji.charger_service",
    "dji.network_service",
    "dji.arhome_service",
    "dji.sw_uav_service",
    "mount.blackbox",
    "dji.agent_service",
    "dji.ftpd_service",
    "dji.sdrs_agent_service",
}

PARTITION_DEVICE_HELPER = """partition_device() {
    name=${1##*/}
    while IFS= read -r property; do
        case "$property" in
            "DEVNAME=$name"|"DEVNAME=block/$name")
                printf '/dev/%s\\n' "${property#DEVNAME=}"
                return 0
                ;;
        esac
    done < "$1/uevent"
    return 1
}"""


def _read_verified(path: Path, expected_sha256: str) -> bytes:
    data = path.read_bytes()
    actual = sha256(data).hexdigest()
    if actual != expected_sha256:
        raise ValueError(f"SHA-256 mismatch for {path}: got {actual}, expected {expected_sha256}")
    return data


def _replace_once(data: bytes, old: bytes, new: bytes) -> bytes:
    if data.count(old) != 1:
        raise ValueError(f"Expected exactly 1 occurrence of {old[:64]!r}, found {data.count(old)}")
    return data.replace(old, new, 1)


def _read_sections(data: bytes) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    header: str | None = None
    for raw in data.decode("utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if not raw[0].isspace():
            header = line
            if header in sections:
                raise ValueError(f"Duplicate init section {header!r}")
            sections[header] = []
        else:
            if header is None:
                raise ValueError(f"Indented line outside init section: {raw!r}")
            sections[header].append(line)
    return sections


def _service_sections(src: bytes, service_names: set[str]) -> dict[str, list[str]]:
    selected: dict[str, list[str]] = {}
    for header, actions in _read_sections(src).items():
        if header.startswith("service ") and header.split()[1] in service_names:
            selected[header] = actions
        elif header.startswith("on property:") and actions:
            words = actions[0].split()
            if len(words) == 2 and words[0] in {"start", "stop"} and words[1] in service_names:
                selected[header] = actions
    found = {h.split()[1] for h in selected if h.startswith("service ")}
    if found != service_names:
        raise ValueError(f"Stock service definitions missing: {service_names - found}")
    return selected


def generate_sd_init_rc(extracted_dir: Path, profile: BuildProfile = PROFILE_35808) -> bytes:
    """Generate the complete retail SD OS sdsvc.x (stock services - 3 excluded + root ADB + DVR)."""
    stock_root = {
        name: _read_verified(extracted_dir / "stock_root" / name, digest)
        for name, (_, digest) in profile.stock_root_files.items()
    }
    sys_init = {
        name: _read_verified(extracted_dir / "system_init" / name, digest)
        for name, digest in STOCK_SYSTEM_INIT_FILES.items()
    }
    product_sh = _read_verified(
        extracted_dir / "stock_configs" / "product_config.sh",
        profile.stock_config_files["product_config.sh"][1],
    )

    stock_rc = _read_sections(stock_root["stock_init.rc"])
    devtmpfs_rc = _read_sections(stock_root["stock_init.devtmpfs.rc"])
    environ_rc = _read_sections(stock_root["stock_init.environ.rc"])
    board_init = _read_sections(sys_init["init.e3t.rc"])

    dsp_debugfs = "mount debugfs /sys/kernel/debug /sys/kernel/debug mode=755"
    if dsp_debugfs not in board_init["on init"]:
        raise ValueError("Missing stock debugfs mount in init.e3t.rc")

    def stock_actions(event: str, *prefixes: str) -> list[str]:
        actions = [line for line in stock_rc[event] if line.startswith(prefixes)]
        if any(not any(line.startswith(p) for line in actions) for p in prefixes):
            raise ValueError(f"Missing expected stock action in {event}")
        return actions

    def stock_lines(event: str, prefixes: tuple[str, ...], *, required: tuple[str, ...] = ()) -> list[str]:
        selected: list[str] = []
        for line in stock_rc[event]:
            if line.startswith(prefixes) and line not in selected:
                selected.append(line)
        for prefix in required:
            if not any(line.startswith(prefix) for line in selected):
                raise ValueError(f"Missing expected stock action {prefix!r} in {event}")
        return selected

    for line in ("write /proc/sys/vm/extra_free_kbytes 61440", "write /proc/sys/vm/min_free_kbytes 12288"):
        if line not in board_init["on fs"]:
            raise ValueError(f"Missing expected stock action {line!r} in init.e3t.rc on fs")

    init_stock_prefixes = (
        "sysclktz ",
        "mount configfs none /config ",
        "mkdir /mnt/runtime ",
        "write /proc/sys/kernel/panic_on_oops ",
        "write /proc/cpu/alignment ",
        "write /proc/sys/kernel/sched_tunable_scaling ",
        "write /proc/sys/kernel/sched_latency_ns ",
        "write /proc/sys/kernel/sched_wakeup_granularity_ns ",
        "write /proc/sys/kernel/randomize_va_space ",
        "write /proc/sys/vm/mmap_min_addr ",
        "write /proc/sys/net/ipv4/ping_group_range ",
        "write /proc/sys/net/unix/max_dgram_qlen ",
        "write /proc/sys/kernel/sched_rt_runtime_us ",
        "write /proc/sys/kernel/sched_rt_period_us ",
        "write /proc/sys/net/core/rmem_max",
        "write /proc/sys/net/core/wmem_max",
        "write /proc/sys/net/ipv4/fwmark_reflect ",
        "write /proc/sys/net/ipv4/tcp_fwmark_accept ",
        "write /proc/sys/net/ipv4/conf/all/accept_redirects ",
        "chmod 0400 /proc/net/fib_trie",
        "mkdir /dev/cpuctl",
        "mount cgroup none /dev/cpuctl ",
        "chown system system /dev/cpuctl",
        "chmod 0666 /dev/cpuctl/tasks",
        "write /dev/cpuctl/cpu.rt_period_us ",
        "write /dev/cpuctl/cpu.rt_runtime_us ",
        "mkdir /dev/cpuset",
        "mount cpuset none /dev/cpuset ",
        "copy /dev/cpuset/",
        "chown system system /dev/cpuset",
        "chmod 0775 /dev/cpuset/system-background",
        "chmod 0664 /dev/cpuset",
        "mkdir /dev/cg2_bpf",
        "mount cgroup2 cg2_bpf /dev/cg2_bpf ",
        "chown root root /dev/cg2_bpf",
        "chmod 0600 /dev/cg2_bpf",
        "mkdir /dev/fscklogs ",
        "mount pstore pstore /sys/fs/pstore ",
        "chown system log /sys/fs/pstore/",
        "chmod 0440 /sys/fs/pstore/",
        "symlink /proc/self/fd /dev/fd",
        "export DOWNLOAD_CACHE ",
        "setrlimit nice ",
        "restorecon_recursive /mnt",
    )
    cfg: dict[str, list[str]] = {
        "on early-init": [
            *devtmpfs_rc["on early-init"],
            *stock_actions(
                "on early-init",
                "write /sys/bus/platform/drivers/omc-v1/f8046000.omc/",
                'write /dev/kmsg "<3>enable omc"',
                "write /proc/1/oom_score_adj ",
                "mount cgroup none /acct ",
                "mkdir /acct/uid",
                "setrlimit nofile ",
                "setrlimit 4 ",
                "mkdir /dev/memcg",
                "mount cgroup none /dev/memcg ",
                "symlink /sys/devices/platform/soc/soc:cam_clk_domain/camfreq ",
                "mount tmpfs tmpfs /tmp ",
                "write /proc/sys/net/unix/max_dgram_qlen ",
                "start logd",
            ),
            "chmod 01777 /tmp",
            "restorecon /tmp",
            "start ueventd",
            "write /dev/.pre_mount_early_done 1",
            "start dji_sdrs_agent",
        ],
        "on init": [
            dsp_debugfs,
            *(line for line in environ_rc["on init"] if len(line.split()) == 3),
            "wait /dev/watchdog 3",
            "start watchdogd",
            *stock_lines(
                "on init",
                init_stock_prefixes,
                required=(
                    "write /proc/sys/kernel/panic_on_oops 1",
                    "write /proc/sys/vm/mmap_min_addr 32768",
                    "mount configfs none /config ",
                    "mount pstore pstore /sys/fs/pstore ",
                    "mkdir /dev/cpuctl",
                    "mount cgroup none /dev/cpuctl ",
                    "mkdir /dev/cpuset",
                    "mount cpuset none /dev/cpuset ",
                    "symlink /proc/self/fd /dev/fd",
                    "setrlimit nice 40 40",
                ),
            ),
            "trigger g3-adb-prepare",
            "chmod 0666 /dev/ion",
            "mkdir /mnt/media_rw 0750 root media_rw",
            f"symlink {MEDIA_TARGET} {DVR_PATH}",
            f"restorecon {STORAGE_CONFIG}",
            f"restorecon {BLACKBOX_CONFIG}",
        ],
        "on late-init": list(stock_rc["on late-init"]),
        "on late-fs": [
            "write /dev/.pre_mount_late_done 1",
            "write /proc/sys/vm/extra_free_kbytes 61440",
            "write /proc/sys/vm/min_free_kbytes 12288",
            "setprop ro.crypto.fuse_sdcard false",
            "chmod 0755 /sys/kernel/debug/tracing",
        ],
        "on post-fs": stock_actions(
            "on post-fs",
            "load_system_props",
            "start logd",
            "start servicemanager",
            "chown system cache /cache",
            "chmod 0770 /cache",
            "restorecon_recursive /cache",
            "chown root log /proc/vmallocinfo",
            "chmod 0440 /proc/vmallocinfo",
            "chown root log /proc/slabinfo",
            "chmod 0440 /proc/slabinfo",
            "chown root system /proc/kmsg",
            "chmod 0440 /proc/kmsg",
            "chown root system /proc/sysrq-trigger",
            "chmod 0220 /proc/sysrq-trigger",
            "chmod 0444 /sys/fs/selinux/policy",
        ),
        "on post-fs-data": [
            *stock_lines(
                "on post-fs-data",
                (
                    "chown system system /data",
                    "chmod 0771 /data",
                    "restorecon /data",
                    "mkdir /data/misc ",
                    "mkdir /data/tombstones ",
                    "mkdir /data/ota ",
                    "mkdir /data/anr ",
                    "mkdir /data/vendor/",
                    "chmod 666 /data/vendor/",
                    "chmod 660 /data/vendor/",
                    "rm /data/vendor/gnss/",
                ),
            ),
            "mkdir /blackbox/camera 0700 root root",
            "mkdir /blackbox/camera/log 0700 root root",
            "mkdir /data/media 0770 media_rw media_rw",
            "restorecon /data/media",
            "mkdir /data/property 0700 root root",
            "mkdir /blackbox/system 0773 root log",
            "restorecon_recursive /blackbox/system",
            "mkdir /blackbox/system/coredump 0770 root log",
            "start tombstoned",
            "start console",
        ],
        "on load_persist_props_action": list(stock_rc["on load_persist_props_action"]),
        "on firmware_mounts_complete": list(stock_rc["on firmware_mounts_complete"]),
    }

    pfd = cfg["on post-fs-data"]
    pfd.insert(pfd.index("restorecon /data") + 1, "start vold")
    # Stock product_config.sh / start_dji_system.sh runtime setup skipped by
    # the generated init profile: zram swap, deferred initcalls, sysctl and
    # sys_perf_monitor cap. Runs before the heavy media/radio services start.
    pfd.append("start sd_boot_init")

    # Build on boot actions from verified stock product_config.sh
    expected_props = PRODUCT_PROPERTIES | set(profile.extra_product_properties)
    product_actions = []
    for line in product_sh.decode("utf-8").splitlines():
        words = line.split()
        if len(words) == 3 and words[0] == "setprop" and words[1] in expected_props and words[2] == "1":
            product_actions.append(line.strip())
    if len(product_actions) != len(expected_props) or {l.split()[1] for l in product_actions} != expected_props:
        raise ValueError("Unexpected stock product_config.sh property sequence")

    boot_stock_actions = stock_lines(
        "on boot",
        (
            "chown ",
            "chmod ",
            "ifup lo",
            "hostname localhost",
            "domainname localdomain",
            "write /proc/sys/net/core/xfrm_acq_expires ",
            "write /proc/sys/vm/overcommit_memory ",
            "write /proc/sys/vm/dirty_expire_centisecs ",
            "write /proc/sys/vm/dirty_writeback_centisecs ",
            "write /proc/sys/vm/dirty_background_ratio ",
        ),
        required=(
            "write /proc/sys/vm/overcommit_memory 1",
            "write /proc/sys/vm/dirty_background_ratio 5",
        ),
    )
    module_actions = []
    for name in STOCK_MODULES:
        module_actions.append(
            f"insmod /system/lib/modules/{name}.ko {STOCK_MODULE_OPTIONS.get(name, '')}".rstrip()
        )
        if name == "icc_chnl":
            # Stock product_module_config() initializes ICC via /proc/driver/icc.
            module_actions.extend([
                'write /proc/driver/icc "send 3.0"',
                'write /proc/driver/icc "log info"',
            ])
    boot_actions = [
        *boot_stock_actions,
        "setprop usb.init 1",
        "setprop ro.vendor.gnsschip marlin3lite",
        "setprop ro.vendor.wcn.gpschip marlin3lite",
        "start vendor.configstore-hal",
        "start netd",
        "start usb_bulk_raw",
        "start usb_bulk_raw_04",
        "start usb_bulk_raw_05",
        "start usb_bulk_raw_06",
        "start usb_bulk_raw_01",
        *module_actions,
        "wait /dev/hantrodec 3",
        "start kernel_log",
        "start upgrade_log",
        "start system_log",
        "setprop coredump_monitor.enable 1",
        "wait /dev/teepriv0 3",
        "start tee-supplicant",
    ]
    for action in product_actions:
        prop = action.split()[1]
        if prop == "dji.glasses_service":
            boot_actions.append("start sd_tinkerglass_boot")
            continue
        boot_actions.append(action)
        if prop == "dji.config_store":
            boot_actions.append("start dji_config_store")
        elif prop == "dji.blackbox_service_v2":
            boot_actions.append("start dji_blackbox_v2")
        elif prop == "dji.dsp_service":
            boot_actions.append("start cam_logcat")
    boot_actions.append("start sys_perf_log")
    cfg["on boot"] = boot_actions

    # Add base stock services
    services: dict[str, list[str]] = {}
    for name in BASE_SERVICE_FILES:
        src = sys_init[name].replace(b"\r\n", b"\n")
        if name == "logd.rc":
            src = src.split(b"\non fs\n", 1)[0]
        secs = _read_sections(src)
        if name == "dji_camera3.rc":
            secs = {
                h: secs[h]
                for h in (
                    "service dji_camera3 /system/bin/start_dji_camera.sh",
                    "on property:dji.camera_service=1",
                    "on property:dji.camera_service=0",
                )
            }
        services.update(secs)
    for h in (
        "service dji_dsp /system/bin/ss_dsp_manager",
        "on property:dji.dsp_service=1",
        "on property:dji.dsp_service=0",
    ):
        services[h] = stock_rc[h]
    for h, acts in services.items():
        if h.startswith("service servicemanager "):
            acts = [l for l in acts if l != "critical" and not l.startswith("onrestart ")]
        cfg[h] = acts

    # Add core SD OS services (ueventd, watchdogd, tee-supplicant, unauthenticated root adbd matching stock)
    cfg["service ueventd /sbin/ueventd"] = ["user root", "seclabel u:r:ueventd:s0", "disabled", "oneshot"]
    cfg["service watchdogd /sbin/watchdogd 2 6"] = ["user root", "seclabel u:r:watchdogd:s0", "disabled", "oneshot"]
    cfg["service tee-supplicant /system/bin/tee-supplicant"] = [
        "user root",
        "group root",
        "seclabel u:r:dji_services:s0",
        "disabled",
    ]
    cfg["service adbd /system/bin/adbd --root_seclabel=u:r:su:s0"] = ["class core", "seclabel u:r:adbd:s0", "disabled"]
    for svc_name, svc_arg in (
        ("usb_bulk_raw", ""),
        ("usb_bulk_raw_04", " 4"),
        ("usb_bulk_raw_05", " 5"),
        ("usb_bulk_raw_06", " 6"),
        ("usb_bulk_raw_01", " 1"),
    ):
        cfg[f"service {svc_name} /system/bin/usb_bulk_raw{svc_arg}"] = [
            "class core",
            "seclabel u:r:dji_services:s0",
            "disabled",
        ]
    # Opt-in zero-bounce TinkerGlass boot handoff (replaces stock dji.glasses_service=1 trigger).
    # Script is staged from verified initramfs to /cache/sd_tinkerglass_boot.sh on every boot.
    cfg["service sd_tinkerglass_boot /system/bin/sh /cache/sd_tinkerglass_boot.sh"] = [
        "user root",
        "group root",
        "seclabel u:r:dji_services:s0",
        "disabled",
        "oneshot",
    ]
    # Stock runtime setup skipped by the generated init profile: zram swap,
    # deferred initcalls, stock sysctls and sys_perf_monitor CPU cap
    # (product_config.sh / start_dji_system.sh). Runs before services start.
    cfg["service sd_boot_init /system/bin/sh /cache/sd_boot_init.sh"] = [
        "user root",
        "group root",
        "seclabel u:r:dji_services:s0",
        "disabled",
        "oneshot",
    ]
    cfg["on g3-adb-prepare"] = [
        "ifup lo",
        "mount configfs none /sys/kernel/config",
        "mkdir /dev/usb-ffs 0755 root root",
        "mkdir /dev/usb-ffs/adb 0770 shell shell",
        "mkdir /dev/usb-ffs/bulk 0770 root root",
        "mkdir /dev/usb-ffs/bulk4 0770 root root",
        "mkdir /dev/usb-ffs/bulk5 0770 root root",
        "mkdir /dev/usb-ffs/bulk6 0770 root root",
        "mkdir /dev/usb-ffs/bulk1 0770 root root",
        "mkdir /sys/kernel/config/usb_gadget/g1",
        "write /sys/kernel/config/usb_gadget/g1/idVendor 0x2ca3",
        "write /sys/kernel/config/usb_gadget/g1/idProduct 0x0020",
        "mkdir /sys/kernel/config/usb_gadget/g1/strings/0x409",
        "write /sys/kernel/config/usb_gadget/g1/strings/0x409/serialnumber G3SDADB",
        "write /sys/kernel/config/usb_gadget/g1/strings/0x409/manufacturer DJI",
        'write /sys/kernel/config/usb_gadget/g1/strings/0x409/product "Goggles 3 SD ADB"',
        "mkdir /sys/kernel/config/usb_gadget/g1/configs/c.1",
        "mkdir /sys/kernel/config/usb_gadget/g1/configs/c.1/strings/0x409",
        "write /sys/kernel/config/usb_gadget/g1/configs/c.1/strings/0x409/configuration adb",
        "mkdir /sys/kernel/config/usb_gadget/g1/functions/rndis.0",
        "mkdir /sys/kernel/config/usb_gadget/g1/functions/mass_storage.0",
        "mkdir /sys/kernel/config/usb_gadget/g1/functions/ffs.bulk",
        "mkdir /sys/kernel/config/usb_gadget/g1/functions/ffs.bulk4",
        "mkdir /sys/kernel/config/usb_gadget/g1/functions/ffs.bulk5",
        "mkdir /sys/kernel/config/usb_gadget/g1/functions/ffs.bulk6",
        "mkdir /sys/kernel/config/usb_gadget/g1/functions/ffs.bulk1",
        "mkdir /sys/kernel/config/usb_gadget/g1/functions/ffs.adb",
        "mkdir /sys/kernel/config/usb_gadget/g1/functions/acm.0",
        "mount functionfs adb /dev/usb-ffs/adb mode=0777,uid=2000,gid=2000",
        "mount functionfs bulk /dev/usb-ffs/bulk mode=0777,uid=2000,gid=2000",
        "mount functionfs bulk4 /dev/usb-ffs/bulk4 mode=0777,uid=2000,gid=2000",
        "mount functionfs bulk5 /dev/usb-ffs/bulk5 mode=0777,uid=2000,gid=2000",
        "mount functionfs bulk6 /dev/usb-ffs/bulk6 mode=0777,uid=2000,gid=2000",
        "mount functionfs bulk1 /dev/usb-ffs/bulk1 mode=0777,uid=2000,gid=2000",
        "setprop service.adb.tcp.port -1",
        "setprop sys.usb.config adb",
    ]
    cfg["on property:sys.usb.config=none"] = [
        'write /sys/kernel/config/usb_gadget/g1/UDC ""',
        "stop adbd",
        "rm /sys/kernel/config/usb_gadget/g1/configs/c.1/f1",
        "rm /sys/kernel/config/usb_gadget/g1/configs/c.1/f2",
        "rm /sys/kernel/config/usb_gadget/g1/configs/c.1/f3",
        "rm /sys/kernel/config/usb_gadget/g1/configs/c.1/f4",
        "rm /sys/kernel/config/usb_gadget/g1/configs/c.1/f5",
        "rm /sys/kernel/config/usb_gadget/g1/configs/c.1/f6",
        "rm /sys/kernel/config/usb_gadget/g1/configs/c.1/f7",
        "rm /sys/kernel/config/usb_gadget/g1/configs/c.1/f8",
        "setprop sys.usb.state ${sys.usb.config}",
    ]
    cfg["on property:sys.usb.config=adb"] = [
        "start adbd",
        "wait /dev/usb-ffs/adb/ep2 5",
        "wait /sys/class/udc/f9100000.usb 5",
        'write /sys/kernel/config/usb_gadget/g1/configs/c.1/strings/0x409/configuration "adb"',
        "symlink /sys/kernel/config/usb_gadget/g1/functions/ffs.adb /sys/kernel/config/usb_gadget/g1/configs/c.1/f1",
        'write /sys/kernel/config/usb_gadget/g1/UDC "f9100000.usb"',
        "write /sys/class/typec_usb_0/typec_usb/otg_state 1",
        "setprop sys.usb.state ${sys.usb.config}",
    ]
    cfg["on property:sys.usb.config=rndis,mass_storage,bulk,acm,adb"] = [
        "start adbd",
        "wait /dev/usb-ffs/adb/ep2 5",
        'write /sys/kernel/config/usb_gadget/g1/configs/c.1/strings/0x409/configuration "rndis,mass_storage,bulk,acm,adb"',
        "symlink /sys/kernel/config/usb_gadget/g1/functions/rndis.0 /sys/kernel/config/usb_gadget/g1/configs/c.1/f1",
        "symlink /sys/kernel/config/usb_gadget/g1/functions/mass_storage.0 /sys/kernel/config/usb_gadget/g1/configs/c.1/f2",
        "symlink /sys/kernel/config/usb_gadget/g1/functions/ffs.bulk /sys/kernel/config/usb_gadget/g1/configs/c.1/f3",
        "symlink /sys/kernel/config/usb_gadget/g1/functions/ffs.bulk4 /sys/kernel/config/usb_gadget/g1/configs/c.1/f4",
        "symlink /sys/kernel/config/usb_gadget/g1/functions/ffs.bulk5 /sys/kernel/config/usb_gadget/g1/configs/c.1/f5",
        "symlink /sys/kernel/config/usb_gadget/g1/functions/ffs.bulk6 /sys/kernel/config/usb_gadget/g1/configs/c.1/f6",
        "symlink /sys/kernel/config/usb_gadget/g1/functions/ffs.bulk1 /sys/kernel/config/usb_gadget/g1/configs/c.1/f7",
        "symlink /sys/kernel/config/usb_gadget/g1/functions/ffs.adb /sys/kernel/config/usb_gadget/g1/configs/c.1/f8",
        'write /sys/kernel/config/usb_gadget/g1/UDC "f9100000.usb"',
        "setprop sys.usb.state ${sys.usb.config}",
    ]
    cfg["on property:sys.usb.config=rndis,mass_storage,bulk,acm"] = [
        'write /sys/kernel/config/usb_gadget/g1/configs/c.1/strings/0x409/configuration "rndis,mass_storage,bulk,acm"',
        "symlink /sys/kernel/config/usb_gadget/g1/functions/rndis.0 /sys/kernel/config/usb_gadget/g1/configs/c.1/f1",
        "symlink /sys/kernel/config/usb_gadget/g1/functions/mass_storage.0 /sys/kernel/config/usb_gadget/g1/configs/c.1/f2",
        "symlink /sys/kernel/config/usb_gadget/g1/functions/ffs.bulk /sys/kernel/config/usb_gadget/g1/configs/c.1/f3",
        "symlink /sys/kernel/config/usb_gadget/g1/functions/ffs.bulk4 /sys/kernel/config/usb_gadget/g1/configs/c.1/f4",
        "symlink /sys/kernel/config/usb_gadget/g1/functions/ffs.bulk5 /sys/kernel/config/usb_gadget/g1/configs/c.1/f5",
        "symlink /sys/kernel/config/usb_gadget/g1/functions/ffs.bulk6 /sys/kernel/config/usb_gadget/g1/configs/c.1/f6",
        "symlink /sys/kernel/config/usb_gadget/g1/functions/ffs.bulk1 /sys/kernel/config/usb_gadget/g1/configs/c.1/f7",
        'write /sys/kernel/config/usb_gadget/g1/UDC "f9100000.usb"',
        "setprop sys.usb.state ${sys.usb.config}",
    ]

    # Add remaining stock integration services
    root_services = ROOT_SERVICES | set(profile.extra_root_services)
    extras = _service_sections(stock_root["stock_init.rc"], root_services)
    for name, svc_set in INTEGRATION_SERVICE_SOURCES.items():
        src = sys_init[name]
        if name == "vold.rc":
            src = re.sub(rb"\\[ \t]*\r?\n[ \t]*", b" ", src)
        extras.update(_service_sections(src, svc_set))
    if cfg.keys() & extras.keys():
        raise ValueError(f"Overlapping init sections: {cfg.keys() & extras.keys()}")
    cfg.update(extras)

    # Safety assertions: excluded services/properties must NEVER appear
    declared = [h.split()[1] for h in cfg if h.startswith("service ")]
    if len(set(declared)) != len(declared) or EXCLUDED_SERVICES.intersection(declared):
        raise ValueError("Excluded or duplicate service found in generated SD init RC")
    for h, acts in cfg.items():
        if any(p in h for p in EXCLUDED_PROPERTIES):
            raise ValueError(f"Excluded property in section header: {h}")
        for line in acts:
            words = line.split()
            if words[0] in {"start", "stop", "restart"} and words[1] not in declared:
                raise ValueError(f"Action references undefined/excluded service: {line}")
            if (
                words[0] in {"exec", "exec_start", "mount_all", "pre_mount_all", "installkey", "class_start"}
                or "/dev/block/" in line
                or any(p in line for p in EXCLUDED_PROPERTIES)
            ):
                raise ValueError(f"Forbidden action in SD init profile: {line}")

    rendered = (
        f"# Build {profile.build_incremental} SD OS init profile "
        f"(generated from user's stock build {profile.build_incremental}).\n\n"
    ) + "\n\n".join(
        "\n".join([h, *(f"    {l}" for l in acts)]) for h, acts in cfg.items()
    ) + "\n"
    return rendered.encode("utf-8")


def generate_dvr_storage_json(extracted_dir: Path, profile: BuildProfile = PROFILE_35808) -> bytes:
    """Patch user's stock media_storage_conf.json to route goggles DVR to G3VIDEO."""
    stock = _read_verified(
        extracted_dir / "stock_configs" / "media_storage_conf.json",
        profile.stock_config_files["media_storage_conf.json"][1],
    )
    patched = _replace_once(
        stock,
        b'"vold_client_id": "DUSS_STORAGE_UNKNOWN"',
        b'"vold_client_id": "DUSS_STORAGE_EMMC0"',
    )
    return _replace_once(patched, b'"check_speed": true', b'"check_speed": false')


def generate_sd_blackbox_json(extracted_dir: Path, profile: BuildProfile = PROFILE_35808) -> bytes | None:
    """Patch stock blackbox.json so spc_manager measures /blackbox and /data directory sizes (type 0).

    Stock uses type 1 (statfs whole-partition used space), which triggers false
    >4000 MB / >500 MB warnings every ~37 s when /blackbox and /data share G3ROOT.
    Returns None if stock_configs/blackbox.json is absent from an older extract directory.
    """
    src = extracted_dir / "stock_configs" / "blackbox.json"
    if not src.is_file():
        return None
    stock = _read_verified(src, profile.stock_config_files["blackbox.json"][1])
    patched = _replace_once(
        stock,
        b'{"name": "blackbox",   "active": 1, "path": "/blackbox",        "type": 1, "threshold_mb": 4000, "rate_monitor": 1}',
        b'{"name": "blackbox",   "active": 1, "path": "/blackbox",        "type": 0, "threshold_mb": 4000, "rate_monitor": 1}',
    )
    return _replace_once(
        patched,
        b'{"name": "data",       "active": 1, "path": "/data",            "type": 1, "threshold_mb": 500,  "rate_monitor": 0}',
        b'{"name": "data",       "active": 1, "path": "/data",            "type": 0, "threshold_mb": 500,  "rate_monitor": 0}',
    )


def _newc_entry(inode: int, name: str, mode: int, data: bytes = b"", device: tuple[int, int] = (0, 0)) -> bytes:
    encoded = name.encode("ascii") + b"\0"
    header = (
        f"070701{inode:08x}{mode:08x}{0:08x}{0:08x}{1:08x}{0:08x}"
        f"{len(data):08x}{0:08x}{0:08x}{device[0]:08x}{device[1]:08x}"
        f"{len(encoded):08x}{0:08x}"
    ).encode("ascii")
    out = header + encoded
    out += bytes(-len(out) % 4)
    out += data
    out += bytes(-len(data) % 4)
    return out


def _read_cpio_newc(archive_gz: bytes) -> dict[str, tuple[int, bytes, tuple[int, int]]]:
    raw = gzip.decompress(archive_gz)
    pos = 0
    entries: dict[str, tuple[int, bytes, tuple[int, int]]] = {}
    while pos < len(raw):
        if raw[pos:pos + 6] != b"070701":
            raise ValueError(f"Unsupported CPIO magic at {pos:#x}")
        mode = int(raw[pos + 14:pos + 22], 16)
        filesize = int(raw[pos + 54:pos + 62], 16)
        rmajor = int(raw[pos + 78:pos + 86], 16)
        rminor = int(raw[pos + 86:pos + 94], 16)
        namesize = int(raw[pos + 94:pos + 102], 16)
        pos += 110
        name = raw[pos:pos + namesize - 1].decode("utf-8", errors="surrogateescape")
        pos = (pos + namesize + 3) & ~3
        data = raw[pos:pos + filesize]
        pos = (pos + filesize + 3) & ~3
        if name == "TRAILER!!!":
            break
        entries[name] = (mode, data, (rmajor, rminor))
    return entries


def load_alpine_busybox(alpine_initramfs: Path | None, cache_dir: Path) -> tuple[bytes, bytes]:
    """Extract open-source AArch64 BusyBox and musl dynamic linker from an Alpine initramfs."""
    if alpine_initramfs is None:
        cached = cache_dir / "alpine-initramfs-virt-aarch64"
        if not cached.is_file():
            cache_dir.mkdir(parents=True, exist_ok=True)
            print(f"Downloading open-source Alpine AArch64 initramfs from {ALPINE_INITRAMFS_URL} ...")
            with urlopen(ALPINE_INITRAMFS_URL, timeout=60) as resp:
                cached.write_bytes(resp.read())
        alpine_initramfs = cached
    entries = _read_cpio_newc(alpine_initramfs.read_bytes())
    busybox = entries.get("bin/busybox")
    musl = entries.get("lib/ld-musl-aarch64.so.1")
    if busybox is None or musl is None:
        raise ValueError(f"{alpine_initramfs} does not contain bin/busybox and lib/ld-musl-aarch64.so.1")
    return busybox[1], musl[1]


def build_initramfs(
    extracted_dir: Path,
    root_uuid: str,
    fixture_id: str,
    attempt: str,
    zig: Path,
    alpine_initramfs: Path | None,
    cache_dir: Path,
    *,
    profile: BuildProfile = PROFILE_35808,
    card_rc_sha256: str | None = None,
    splash: str | Path | None = None,
) -> tuple[bytes, dict[str, bytes], dict]:
    """Assemble rootfs.cpio.gz and generated SD config files from the user's extracted stock files."""
    busybox, musl = load_alpine_busybox(alpine_initramfs, cache_dir)

    with TemporaryDirectory() as tmp:
        sd_mount = compile_static_aarch64(
            zig,
            C_DIR / "sd_android_mount.c",
            Path(tmp) / "sd-mount",
            extra_flags=(f'-DG3_SUBTREE="{profile.subtree_name}"',),
        )

    sd_fstab = (SCRIPTS_DIR / "sd_android.fstab").read_bytes().replace(b"\r\n", b"\n")
    early_mount_rc = (SCRIPTS_DIR / "sd_android_early_mount.rc").read_bytes().replace(b"\r\n", b"\n")
    sd_init_rc = generate_sd_init_rc(extracted_dir, profile=profile)
    dvr_storage = generate_dvr_storage_json(extracted_dir, profile=profile)
    sd_blackbox = generate_sd_blackbox_json(extracted_dir, profile=profile)

    stock_fstab = _read_verified(
        extracted_dir / "stock_configs" / "fstab.e3t",
        profile.stock_config_files["fstab.e3t"][1],
    )
    media_rows = [l for l in stock_fstab.splitlines() if l.startswith(MEDIA_SOURCE.encode("ascii"))]
    if len(media_rows) != 1:
        raise ValueError("Expected one /dev/block/by-name/media row in stock fstab.e3t")
    vold_fstab = sd_fstab.rstrip() + b"\n" + media_rows[0] + b"\n"

    # Verify stock dji.json hash and module hashes captured from user's goggles
    dji_json_sha = profile.stock_config_files["dji.json"][1]
    _read_verified(extracted_dir / "stock_configs" / "dji.json", dji_json_sha)
    modules_manifest = extracted_dir / "modules.sha256"
    if not modules_manifest.is_file():
        raise FileNotFoundError(f"Missing {modules_manifest} (run `second-sight extract` first)")
    module_hashes: dict[str, str] = {}
    for line in modules_manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, rel_path = line.split(maxsplit=1)
        module_hashes[rel_path.strip()] = digest.strip()
    expected_mod_paths = [f"system/lib/modules/{m}.ko" for m in STOCK_MODULES]
    if set(expected_mod_paths) - set(module_hashes):
        raise ValueError(f"Missing stock module hashes: {sorted(set(expected_mod_paths) - set(module_hashes))}")
    selected_modules = {p: module_hashes[p] for p in expected_mod_paths}

    # Render PID 1 bootstrap script
    template = (SCRIPTS_DIR / "sd_android_bootstrap.sh").read_text(encoding="utf-8").replace("\r\n", "\n")
    rc_hash = sha256(sd_init_rc).hexdigest()
    expected_card_rc_hash = card_rc_sha256 or rc_hash
    fstab_hash = sha256(sd_fstab).hexdigest()
    early_hash = sha256(early_mount_rc).hexdigest()

    replacements = {
        "ATTEMPT": attempt,
        "ROOT_UUID": root_uuid,
        "FIXTURE_ID": fixture_id,
        "INIT_HASH": STOCK_INIT_BIN_SHA256,
        "RC_HASH": expected_card_rc_hash,
        "FSTAB_HASH": fstab_hash,
        "EARLY_MOUNT_RC_HASH": early_hash,
        "PARTITION_DEVICE": PARTITION_DEVICE_HELPER,
    }
    for key, val in replacements.items():
        tok = f"@{key}@"
        if template.count(tok) != 1:
            raise ValueError(f"Expected one {tok} placeholder in sd_android_bootstrap.sh")
        template = template.replace(tok, val)

    script = template.encode("ascii")
    template_subtree = b".g3-android-BUILD"
    if len(profile.subtree_name.encode("ascii")) != len(template_subtree):
        raise ValueError("Profile subtree name length differs from bootstrap template slot")
    if script.count(template_subtree) != 4:
        raise ValueError("Expected four .g3-android-BUILD subtree references in bootstrap template")
    script = script.replace(template_subtree, profile.subtree_name.encode("ascii"))
    script = _replace_once(script, b"androidboot.init_rc=/init.rc", f"androidboot.init_rc=/{PROFILE_NAME}".encode("ascii"))
    if script.count(b"$root/init.rc") != 2:
        raise ValueError("Expected two $root/init.rc references in bootstrap template")
    script = script.replace(b"$root/init.rc", f"$root/{PROFILE_NAME}".encode("ascii"))

    # Extend writable bind mounts to include /cali and /factory_data (matching stock)
    script = _replace_once(script, b"/data|/cache|/blackbox", b"/data|/cache|/blackbox|/cali|/factory_data")
    script = _replace_once(
        script,
        b'done < "$fstab"\n',
        (
            'done <<G3_SD_MOUNTS\n'
            '$("$bb" cat "$fstab")\n'
            "/cali /cali none bind,rw,nosuid,nodev defaults\n"
            "/factory_data /factory_data none bind,rw,nosuid,nodev defaults\n"
            "G3_SD_MOUNTS\n"
        ).encode("ascii"),
    )
    script = _replace_once(script, b"'/blackbox /cache /data '", b"'/factory_data /cali /blackbox /cache /data '")

    # Add stock dji.json and module hash verification before unmounting ro card check
    checks = "\n".join([
        f"printf '%s  %s\\n' '{dji_json_sha}' \"$root/system/etc/dji.json\" | "
        '"$bb" sha256sum -c - >/dev/null || restart_stock SD_STOCK_DJI_JSON_MISMATCH',
        '[ -d "$root/system/lib/modules" ] && [ ! -L "$root/system/lib/modules" ] && '
        '[ ! -L "$root/system/lib" ] || restart_stock SD_MODULE_DIR_INVALID',
        '[ ! -L "$root/data/media" ] && { [ ! -e "$root/data/media" ] || [ -d "$root/data/media" ]; } '
        "|| restart_stock SD_MEDIA_TARGET_INVALID",
        "for module in " + " ".join(selected_modules) + "; do",
        '    [ -f "$root/$module" ] && [ ! -L "$root/$module" ] || restart_stock SD_MODULE_MISSING',
        "done",
        '( cd "$root" && "$bb" sha256sum -c - <<\'G3_MODULE_HASHES\'',
        *(f"{digest}  {path}" for path, digest in selected_modules.items()),
        "G3_MODULE_HASHES",
        ') >/dev/null || restart_stock SD_MODULE_HASH_MISMATCH',
    ]) + "\n"
    after_hash = b'"$bb" umount "$card" || restart_stock G3ROOT_UNMOUNT_FAILED\n'
    script = _replace_once(script, after_hash, checks.encode("ascii") + after_hash)

    # Wire G3VENDOR, G3VIDEO vold setup, and DVR storage/init overlays
    before_unmount = b'require_emmc_absent\n"$bb" umount "$readonly"'
    stock_storage_sha = profile.stock_config_files["media_storage_conf.json"][1]
    blackbox_overlay = ""
    if sd_blackbox is not None:
        blackbox_overlay = (
            f'[ ! -L "$target{BLACKBOX_CONFIG}" ] || restart_stock SD_BLACKBOX_CONFIG_LINK\n'
            f"printf '%s  %s\\n' '{STOCK_BLACKBOX_CONF_SHA256}' \"$target{BLACKBOX_CONFIG}\" | "
            '"$bb" sha256sum -c - >/dev/null || restart_stock SD_BLACKBOX_STOCK_CONFIG_MISMATCH\n'
            f'/bin/sd-mount clone /g3-blackbox.json "$target{BLACKBOX_CONFIG}" '
            "|| restart_stock SD_BLACKBOX_CONFIG_MOUNT_FAILED\n"
            f'children="{BLACKBOX_CONFIG} $children"\n'
        )
    setup = (
        'root_partition=$("$bb" readlink -f "/sys/dev/block/$devnum") || restart_stock SD_ROOT_PARTITION_UNKNOWN\n'
        f"vendor_uuid={STOCK_VENDOR_UUID}\n"
        ". /bin/sd-vendor-setup\n"
        ". /bin/sd-vold-setup\n"
        f'[ ! -L "$target{STORAGE_CONFIG}" ] || restart_stock SD_DVR_CONFIG_LINK\n'
        f"printf '%s  %s\\n' '{stock_storage_sha}' \"$target{STORAGE_CONFIG}\" | "
        '"$bb" sha256sum -c - >/dev/null || restart_stock SD_DVR_STOCK_CONFIG_MISMATCH\n'
        f'/bin/sd-mount clone /g3-dvr-storage.json "$target{STORAGE_CONFIG}" '
        "|| restart_stock SD_DVR_CONFIG_MOUNT_FAILED\n"
        f'children="{STORAGE_CONFIG} $children"\n'
        + blackbox_overlay
        + f'/bin/sd-mount clone /g3-dvr-init.rc "$target/{PROFILE_NAME}" '
        "|| restart_stock SD_DVR_INIT_MOUNT_FAILED\n"
        f'children="/{PROFILE_NAME} $children"\n'
        '"$bb" cp /g3-tinkerglass-boot.sh "$target/cache/sd_tinkerglass_boot.sh" '
        "|| restart_stock SD_TG_BOOT_INSTALL_FAILED\n"
        '"$bb" chmod 0644 "$target/cache/sd_tinkerglass_boot.sh" '
        "|| restart_stock SD_TG_BOOT_INSTALL_FAILED\n"
        '"$bb" cp /g3-sd-boot-init.sh "$target/cache/sd_boot_init.sh" '
        "|| restart_stock SD_BOOT_INIT_INSTALL_FAILED\n"
        '"$bb" chmod 0644 "$target/cache/sd_boot_init.sh" '
        "|| restart_stock SD_BOOT_INIT_INSTALL_FAILED\n"
    ).encode("ascii")
    script = _replace_once(script, before_unmount, setup + before_unmount)

    # Early display assets (/logo splash + user's extracted /vendor/firmware/iris/*)
    logo, splash_source = load_splash_logo(splash, extracted_dir)
    iris_files = {
        name: _read_verified(extracted_dir / "iris_firmware" / name, digest)
        for name, digest in STOCK_IRIS_FIRMWARE_SHA256.items()
    }

    entries: list[tuple[str, int, bytes, tuple[int, int]]] = [
        ("bin", 0o040755, b"", (0, 0)),
        ("bin/busybox", 0o100755, busybox, (0, 0)),
        ("lib", 0o040755, b"", (0, 0)),
        ("lib/ld-musl-aarch64.so.1", 0o100755, musl, (0, 0)),
        ("dev", 0o040755, b"", (0, 0)),
        ("dev/console", 0o020600, b"", (5, 1)),
        ("dev/kmsg", 0o020600, b"", (1, 11)),
        ("proc", 0o040755, b"", (0, 0)),
        ("sys", 0o040755, b"", (0, 0)),
        ("newroot", 0o040755, b"", (0, 0)),
        ("init", 0o100755, script, (0, 0)),
        ("vendor", 0o040755, b"", (0, 0)),
        ("vendor/firmware", 0o040755, b"", (0, 0)),
        ("vendor/firmware/iris", 0o040755, b"", (0, 0)),
        *((f"vendor/firmware/iris/{n}", 0o100644, d, (0, 0)) for n, d in iris_files.items()),
        ("logo", 0o100644, logo, (0, 0)),
        ("bin/sd-mount", 0o100755, sd_mount, (0, 0)),
        ("g3card", 0o040755, b"", (0, 0)),
        ("g3readonly", 0o040755, b"", (0, 0)),
        ("g3-vold.fstab", 0o100644, vold_fstab, (0, 0)),
        ("bin/sd-vold-setup", 0o100644, (SCRIPTS_DIR / "sd_android_vold.sh").read_bytes().replace(b"\r\n", b"\n"), (0, 0)),
        ("bin/sd-vendor-setup", 0o100644, (SCRIPTS_DIR / "sd_android_vendor.sh").read_bytes().replace(b"\r\n", b"\n"), (0, 0)),
        ("g3-dvr-storage.json", 0o100644, dvr_storage, (0, 0)),
        *(
            [("g3-blackbox.json", 0o100644, sd_blackbox, (0, 0))]
            if sd_blackbox is not None
            else []
        ),
        ("g3-dvr-init.rc", 0o100644, sd_init_rc, (0, 0)),
        (
            "g3-tinkerglass-boot.sh",
            0o100644,
            (SCRIPTS_DIR / "sd_tinkerglass_boot.sh").read_bytes().replace(b"\r\n", b"\n"),
            (0, 0),
        ),
        (
            "g3-sd-boot-init.sh",
            0o100644,
            (SCRIPTS_DIR / "sd_boot_init.sh").read_bytes().replace(b"\r\n", b"\n"),
            (0, 0),
        ),
    ]

    raw_cpio = b"".join(_newc_entry(i, n, m, d, dev) for i, (n, m, d, dev) in enumerate(entries, 1))
    raw_cpio += _newc_entry(len(entries) + 1, "TRAILER!!!", 0)
    archive = gzip.compress(raw_cpio, mtime=0)

    configs = {
        "fstab.e3t": sd_fstab,
        "init.mount.rc": early_mount_rc,
        PROFILE_NAME: sd_init_rc,
    }
    meta = {
        "rootfs_bytes": len(archive),
        "rootfs_sha256": sha256(archive).hexdigest(),
        "rc_path": PROFILE_NAME,
        "rc_sha256": rc_hash,
        "fstab_sha256": fstab_hash,
        "early_mount_rc_sha256": early_hash,
        "mount_helper_sha256": sha256(sd_mount).hexdigest(),
        "dvr_storage_sha256": sha256(dvr_storage).hexdigest(),
        "blackbox_config_sha256": sha256(sd_blackbox).hexdigest() if sd_blackbox is not None else None,
        "splash_source": splash_source,
        "splash_sha256": sha256(logo).hexdigest(),
        "boot_init_script_sha256": sha256(
            (SCRIPTS_DIR / "sd_boot_init.sh").read_bytes().replace(b"\r\n", b"\n")
        ).hexdigest(),
        "module_count": len(selected_modules),
    }
    return archive, configs, meta
