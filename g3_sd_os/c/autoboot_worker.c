/* MIT License — Clean-room Stage-2 card-present SD OS auto-boot worker
 * with Back-button cancel for DJI Goggles 3 (supported retail builds).
 *
 * Policy:
 *   - Runs on the profile-selected stock build only (exits immediately if already on SD OS).
 *   - Stays 100% stock Enforcing if:
 *       * /data/.g3_sd_boot_disabled exists (kill-switch)
 *       * Back button (KEY_BACK = 0x9e on /dev/input/event0 gpio_keys) is
 *         held or pressed at any time during boot settle / grace window
 *       * No removable SD card with GPT PARTNAME=G3ROOT is inserted
 *   - Once stock display/camera/mic/SDR settle AND the 3s Back-cancel grace
 *     window expires with no Back press:
 *       * Performs exact-address 1-byte selinux_state enforcing -> 0 poke
 *         using /vendor/g3_sd_boot/selinux_phys (derived from user's kallsyms)
 *       * Execs /system/bin/sh /vendor/g3_sd_boot/autoboot.sh which verifies
 *         payload.sha256 + exact G3ROOT UUID, unmounts sdcard0, quiesces
 *         hardware, and executes kexec into the SD OS.
 */

#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/utsname.h>
#include <sys/wait.h>
#include <unistd.h>

#define BASE_DIR "/vendor/g3_sd_boot"
#define SCRIPT_PATH BASE_DIR "/autoboot.sh"
#define SELINUX_PHYS_PATH BASE_DIR "/selinux_phys"
#define DISABLED_PATH "/data/.g3_sd_boot_disabled"
#define LOG_PATH "/data/g3_sd_boot.log"
#define KMSG_PATH "/dev/kmsg"
#define EVENT0_PATH "/dev/input/event0"
#define SD_HOST_PATH "/sys/bus/platform/devices/f9304000.dwsd0/mmc_host"
#ifndef EXPECTED_RELEASE
#error "EXPECTED_RELEASE must be defined by the profile-aware installer"
#endif

#ifndef KEY_BACK
#define KEY_BACK 158
#endif

static void log_line(const char *msg)
{
    size_t len = strlen(msg);
    int fd = open(LOG_PATH, O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd >= 0) {
        (void)write(fd, msg, len);
        (void)write(fd, "\n", 1);
        close(fd);
    }
    fd = open(KMSG_PATH, O_WRONLY | O_CLOEXEC);
    if (fd >= 0) {
        (void)write(fd, msg, len);
        (void)write(fd, "\n", 1);
        close(fd);
    }
}

static void reset_log(void)
{
    int fd = open(LOG_PATH, O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd >= 0) {
        close(fd);
    }
}

static int file_exists(const char *path)
{
    struct stat st;
    if (lstat(path, &st) == 0) {
        return 1;
    }
    return errno != ENOENT;
}

static int read_text(const char *path, char *buf, size_t cap)
{
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return -1;
    }
    ssize_t n = read(fd, buf, cap - 1);
    close(fd);
    if (n < 0) {
        return -1;
    }
    buf[n] = '\0';
    return (int)n;
}

static int open_gpio_keys(void)
{
    int fd = open(EVENT0_PATH, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) {
        return -1;
    }
    char name[64];
    memset(name, 0, sizeof(name));
    if (ioctl(fd, EVIOCGNAME(sizeof(name)), name) < 0 || strcmp(name, "gpio_keys") != 0) {
        close(fd);
        return -1;
    }
    return fd;
}

static int back_button_triggered(int evfd)
{
    if (evfd < 0) {
        return 1; /* Fail-safe: unreadable input cancels auto-boot */
    }
    unsigned char bits[96];
    memset(bits, 0, sizeof(bits));
    if (ioctl(evfd, EVIOCGKEY(sizeof(bits)), bits) < 0) {
        return 1;
    }
    if ((bits[KEY_BACK / 8] >> (KEY_BACK % 8)) & 1) {
        return 1;
    }
    struct input_event ev;
    for (;;) {
        ssize_t n = read(evfd, &ev, sizeof(ev));
        if (n < (ssize_t)sizeof(ev)) {
            break;
        }
        if (ev.type == EV_KEY && ev.code == KEY_BACK && ev.value != 0) {
            return 1;
        }
    }
    return 0;
}

static int has_g3root_sd_partition(void)
{
    /* Walk /sys/bus/platform/devices/f9304000.dwsd0/mmc_host/mmcX/mmcX:Y/block/mmcblkZ/mmcblkZpN/uevent
     * purely via sysfs (zero block-device open under Enforcing). */
    DIR *d1 = opendir(SD_HOST_PATH);
    if (!d1) {
        return 0;
    }
    struct dirent *e1;
    int found = 0;
    while (!found && (e1 = readdir(d1)) != NULL) {
        if (strncmp(e1->d_name, "mmc", 3) != 0) continue;
        char p1[256];
        snprintf(p1, sizeof(p1), "%s/%s", SD_HOST_PATH, e1->d_name);
        DIR *d2 = opendir(p1);
        if (!d2) continue;
        struct dirent *e2;
        while (!found && (e2 = readdir(d2)) != NULL) {
            if (strncmp(e2->d_name, "mmc", 3) != 0 || !strchr(e2->d_name, ':')) continue;
            char p2[320];
            snprintf(p2, sizeof(p2), "%s/%s/block", p1, e2->d_name);
            DIR *d3 = opendir(p2);
            if (!d3) continue;
            struct dirent *e3;
            while (!found && (e3 = readdir(d3)) != NULL) {
                if (strncmp(e3->d_name, "mmcblk", 6) != 0) continue;
                char p3[384];
                snprintf(p3, sizeof(p3), "%s/%s", p2, e3->d_name);
                DIR *d4 = opendir(p3);
                if (!d4) continue;
                struct dirent *e4;
                while (!found && (e4 = readdir(d4)) != NULL) {
                    if (strncmp(e4->d_name, e3->d_name, strlen(e3->d_name)) != 0) continue;
                    if (e4->d_name[strlen(e3->d_name)] != 'p') continue;
                    char uev[448];
                    char text[512];
                    snprintf(uev, sizeof(uev), "%s/%s/uevent", p3, e4->d_name);
                    if (read_text(uev, text, sizeof(text)) > 0 &&
                        (strstr(text, "PARTNAME=G3ROOT") != NULL ||
                         strstr(text, "PARTNAME=G3VENDOR") != NULL)) {
                        found = 1;
                    }
                }
                closedir(d4);
            }
            closedir(d3);
        }
        closedir(d2);
    }
    closedir(d1);
    return found;
}

static int proc_running(const char *comm)
{
    DIR *dp = opendir("/proc");
    if (!dp) {
        return 0;
    }
    struct dirent *de;
    int found = 0;
    while (!found && (de = readdir(dp)) != NULL) {
        if (de->d_name[0] < '0' || de->d_name[0] > '9') continue;
        char p[64];
        char buf[64];
        snprintf(p, sizeof(p), "/proc/%s/comm", de->d_name);
        int n = read_text(p, buf, sizeof(buf));
        if (n > 0) {
            while (n > 0 && (buf[n - 1] == '\n' || buf[n - 1] == '\r')) buf[--n] = '\0';
            if (strcmp(buf, comm) == 0) {
                found = 1;
            }
        }
    }
    closedir(dp);
    return found;
}

static int display_ready(void)
{
    char buf[4096];
    if (read_text("/proc/display/status", buf, sizeof(buf)) <= 0) {
        return 0;
    }
    int count = 0;
    const char *p = buf;
    while ((p = strstr(p, "out port:")) != NULL) {
        const char *nl = strchr(p, '\n');
        const char *on = strstr(p, "(on:1)");
        if (on && (!nl || on < nl)) {
            count++;
        }
        p += 9;
    }
    return count == 2;
}

static int stock_services_settled(void)
{
    return display_ready() &&
           proc_running("dji_glasses") &&
           proc_running("dji_camera3") &&
           proc_running("dji_gfsk_agent") &&
           proc_running("dji_sdrs_agent");
}

static uint64_t g_selinux_phys = 0;
static int g_we_flipped_selinux = 0;

static int set_selinux_permissive(void)
{
    char enf[16];
    if (read_text("/sys/fs/selinux/enforce", enf, sizeof(enf)) > 0 && enf[0] == '0') {
        return 0; /* Already permissive */
    }
    char hex[64];
    if (read_text(SELINUX_PHYS_PATH, hex, sizeof(hex)) <= 0) {
        log_line("G3_AUTOBOOT fail: missing selinux_phys");
        return -1;
    }
    char *endp = NULL;
    unsigned long long phys = strtoull(hex, &endp, 0);
    if (!endp || phys < 0x80000ULL || phys > 0x3b9ffff8ULL || (phys & 7ULL) != 0) {
        log_line("G3_AUTOBOOT fail: invalid selinux_phys");
        return -1;
    }
    int mem = open("/dev/mem", O_RDWR | O_SYNC | O_CLOEXEC | O_NOFOLLOW);
    if (mem < 0) {
        log_line("G3_AUTOBOOT fail: cannot open /dev/mem");
        return -1;
    }
    uint32_t word = 0;
    if (pread(mem, &word, sizeof(word), (off_t)phys) != sizeof(word)) {
        close(mem);
        log_line("G3_AUTOBOOT fail: pread selinux_state");
        return -1;
    }
    if (word != 0x01000100U) {
        close(mem);
        char msg[96];
        snprintf(msg, sizeof(msg), "G3_AUTOBOOT fail: unexpected selinux word=0x%08x", word);
        log_line(msg);
        return -1;
    }
    uint32_t next = 0x01000000U;
    if (pwrite(mem, &next, sizeof(next), (off_t)phys) != sizeof(next)) {
        close(mem);
        log_line("G3_AUTOBOOT fail: pwrite selinux_state");
        return -1;
    }
    close(mem);

    if (read_text("/sys/fs/selinux/enforce", enf, sizeof(enf)) <= 0 || enf[0] != '0') {
        log_line("G3_AUTOBOOT fail: permissive not confirmed");
        return -1;
    }
    g_selinux_phys = phys;
    g_we_flipped_selinux = 1;
    return 0;
}

static void restore_selinux_enforcing(void)
{
    if (!g_we_flipped_selinux || g_selinux_phys == 0) {
        return;
    }
    int mem = open("/dev/mem", O_RDWR | O_SYNC | O_CLOEXEC | O_NOFOLLOW);
    if (mem < 0) {
        return;
    }
    uint32_t word = 0;
    if (pread(mem, &word, sizeof(word), (off_t)g_selinux_phys) == sizeof(word) && word == 0x01000000U) {
        uint32_t back = 0x01000100U;
        (void)pwrite(mem, &back, sizeof(back), (off_t)g_selinux_phys);
    }
    close(mem);
    g_we_flipped_selinux = 0;
}

int main(void)
{
    if (geteuid() != 0) {
        return 0;
    }
    if (file_exists(DISABLED_PATH)) {
        return 0;
    }

    struct utsname uts;
    if (uname(&uts) != 0 || strcmp(uts.release, EXPECTED_RELEASE) != 0) {
        return 0;
    }
    char cmdline[2048];
    if (read_text("/proc/cmdline", cmdline, sizeof(cmdline)) <= 0 ||
        strstr(cmdline, "androidboot.init_rc=") != NULL) {
        return 0; /* Already on SD OS */
    }
    char kloaded[16];
    if (read_text("/sys/kernel/kexec_loaded", kloaded, sizeof(kloaded)) <= 0 || kloaded[0] != '0') {
        return 0;
    }

    reset_log();

    /* Step 1: Check for removable G3ROOT SD card via pure sysfs under Enforcing.
     * If no G3ROOT card is present, exit without ever touching /dev/mem or SELinux. */
    int card_found = 0;
    for (int i = 0; i < 60; i++) {
        if (has_g3root_sd_partition()) {
            card_found = 1;
            break;
        }
        usleep(100000);
    }
    if (!card_found) {
        log_line("G3_AUTOBOOT no G3ROOT SD card inserted; staying on stock Enforcing");
        return 0;
    }

    /* Step 2: G3ROOT card is present. Enable temporary permissive so event0 ioctl
     * (Back-button check) and /proc service checks succeed. Any cancel or failure
     * immediately restores SELinux Enforcing before exiting. */
    if (set_selinux_permissive() != 0) {
        return 1;
    }

    int evfd = open_gpio_keys();
    if (back_button_triggered(evfd)) {
        log_line("G3_AUTOBOOT cancelled by Back button at start; restoring Enforcing");
        if (evfd >= 0) close(evfd);
        restore_selinux_enforcing();
        return 0;
    }

    log_line("G3_AUTOBOOT G3ROOT card detected; waiting for stock settle (press Back to cancel)");

    /* Step 3: Wait up to 30s for stock display/camera/mic/SDR to settle cleanly */
    int settled = 0;
    for (int i = 0; i < 300; i++) {
        if (back_button_triggered(evfd)) {
            log_line("G3_AUTOBOOT cancelled by Back button during settle; restoring Enforcing");
            close(evfd);
            restore_selinux_enforcing();
            return 0;
        }
        if (stock_services_settled()) {
            settled = 1;
            break;
        }
        usleep(100000);
    }
    if (!settled) {
        log_line("G3_AUTOBOOT timeout waiting for stock services to settle; restoring Enforcing");
        close(evfd);
        restore_selinux_enforcing();
        return 0;
    }

    /* Step 4: 3.0s grace window after display is live so owner can press Back to stay on stock */
    for (int i = 0; i < 30; i++) {
        if (back_button_triggered(evfd)) {
            log_line("G3_AUTOBOOT cancelled by Back button during grace window; restoring Enforcing");
            close(evfd);
            restore_selinux_enforcing();
            return 0;
        }
        usleep(100000);
    }

    if (file_exists(DISABLED_PATH) || back_button_triggered(evfd)) {
        log_line("G3_AUTOBOOT cancelled at final gate; restoring Enforcing");
        close(evfd);
        restore_selinux_enforcing();
        return 0;
    }
    close(evfd);

    log_line("G3_AUTOBOOT launching /vendor/g3_sd_boot/autoboot.sh");
    /* Fork and wait instead of exec: on a successful kexec the kernel takes
     * over and this parent never returns, but on every failure (preflight,
     * service restore, kexec error) the parent restores SELinux Enforcing.
     * The old direct execve left stock permissive after a failed handoff. */
    pid_t pid = fork();
    if (pid < 0) {
        log_line("G3_AUTOBOOT fail: fork autoboot.sh failed; restoring Enforcing");
        restore_selinux_enforcing();
        return 1;
    }
    if (pid == 0) {
        int logfd = open(LOG_PATH, O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW | O_CLOEXEC, 0600);
        if (logfd >= 0) {
            dup2(logfd, 1);
            dup2(logfd, 2);
            close(logfd);
        }
        char *argv[] = { "/system/bin/sh", SCRIPT_PATH, NULL };
        char *envp[] = { "PATH=/system/bin:/system/xbin:/sbin", NULL };
        execve("/system/bin/sh", argv, envp);
        _exit(127);
    }

    int status = 0;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) {
            status = -1;
            break;
        }
    }
    char msg[160];
    if (status >= 0 && WIFEXITED(status)) {
        snprintf(msg, sizeof(msg),
                 "G3_AUTOBOOT autoboot.sh exited status=%d; staying on stock and restoring Enforcing",
                 WEXITSTATUS(status));
    } else if (status >= 0 && WIFSIGNALED(status)) {
        snprintf(msg, sizeof(msg),
                 "G3_AUTOBOOT autoboot.sh killed by signal=%d; staying on stock and restoring Enforcing",
                 WTERMSIG(status));
    } else {
        snprintf(msg, sizeof(msg), "G3_AUTOBOOT waitpid failed; staying on stock and restoring Enforcing");
    }
    log_line(msg);
    restore_selinux_enforcing();
    return 0;
}
