/* MIT License — Clean-room temporary passthrough GPS HAL proxy for one-shot
 * pre-free kernel .init capture on bone-stock Goggles 3 supported retail builds.
 *
 * Contract:
 *   - Built freestanding (-nostdlib -shared -fPIC -fvisibility=hidden).
 *   - Imports ONLY dlopen and dlsym from libdl.so.
 *   - Exports ONLY gps_get_hardware_interface.
 *   - Forward-first: dlopens /vendor/lib64/gps.default.stock.so and forwards
 *     every call to it. If that file is missing or fails to load, returns a
 *     non-NULL safe error GpsInterface stub (NEVER returns NULL).
 *   - Only if euid == 0 AND /blackbox/g3_initcap.arm is a root-owned 0600
 *     regular file, double-forks via raw AArch64 syscalls and execves
 *     /vendor/lib64/g3_initcap/capture so dji_sys is never blocked.
 */

#include <stddef.h>
#include <stdint.h>

#define STOCK_GPS_PATH "/vendor/lib64/gps.default.stock.so"
#define ARM_PATH "/blackbox/g3_initcap.arm"
#define WORKER_PATH "/vendor/lib64/g3_initcap/capture"

#define RTLD_NOW 2
#define RTLD_LOCAL 0

/* Linux AArch64 syscall numbers */
#define NR_openat 56L
#define NR_close 57L
#define NR_fstat 80L
#define NR_exit_group 94L
#define NR_setsid 157L
#define NR_geteuid 175L
#define NR_clone 220L
#define NR_execve 221L
#define NR_wait4 260L

#define AT_FDCWD (-100L)
#define O_RDONLY 0L
#define O_NONBLOCK 04000L
#define O_NOFOLLOW 0100000L
#define O_CLOEXEC 02000000L
#define SIGCHLD 17L

#define S_IFMT 0170000U
#define S_IFREG 0100000U

/* AArch64 kernel struct stat layout (asm-generic/stat.h) */
struct kstat {
    uint64_t st_dev;
    uint64_t st_ino;
    uint32_t st_mode;
    uint32_t st_nlink;
    uint32_t st_uid;
    uint32_t st_gid;
    uint64_t st_rdev;
    uint64_t __pad1;
    int64_t st_size;
    int32_t st_blksize;
    int32_t __pad2;
    int64_t st_blocks;
    int64_t st_atime_sec;
    int64_t st_atime_nsec;
    int64_t st_mtime_sec;
    int64_t st_mtime_nsec;
    int64_t st_ctime_sec;
    int64_t st_ctime_nsec;
    uint32_t __unused[2];
};

extern void *dlopen(const char *filename, int flags);
extern void *dlsym(void *handle, const char *symbol);

static inline long sc0(long nr)
{
    register long x8 __asm__("x8") = nr;
    register long x0 __asm__("x0");
    __asm__ volatile("svc #0" : "=r"(x0) : "r"(x8) : "memory", "cc");
    return x0;
}

static inline long sc1(long nr, long a0)
{
    register long x8 __asm__("x8") = nr;
    register long x0 __asm__("x0") = a0;
    __asm__ volatile("svc #0" : "+r"(x0) : "r"(x8) : "memory", "cc");
    return x0;
}

static inline long sc2(long nr, long a0, long a1)
{
    register long x8 __asm__("x8") = nr;
    register long x0 __asm__("x0") = a0;
    register long x1 __asm__("x1") = a1;
    __asm__ volatile("svc #0" : "+r"(x0) : "r"(x8), "r"(x1) : "memory", "cc");
    return x0;
}

static inline long sc3(long nr, long a0, long a1, long a2)
{
    register long x8 __asm__("x8") = nr;
    register long x0 __asm__("x0") = a0;
    register long x1 __asm__("x1") = a1;
    register long x2 __asm__("x2") = a2;
    __asm__ volatile("svc #0" : "+r"(x0) : "r"(x8), "r"(x1), "r"(x2) : "memory", "cc");
    return x0;
}

static inline long sc4(long nr, long a0, long a1, long a2, long a3)
{
    register long x8 __asm__("x8") = nr;
    register long x0 __asm__("x0") = a0;
    register long x1 __asm__("x1") = a1;
    register long x2 __asm__("x2") = a2;
    register long x3 __asm__("x3") = a3;
    __asm__ volatile("svc #0" : "+r"(x0) : "r"(x8), "r"(x1), "r"(x2), "r"(x3) : "memory", "cc");
    return x0;
}

static inline long sc5(long nr, long a0, long a1, long a2, long a3, long a4)
{
    register long x8 __asm__("x8") = nr;
    register long x0 __asm__("x0") = a0;
    register long x1 __asm__("x1") = a1;
    register long x2 __asm__("x2") = a2;
    register long x3 __asm__("x3") = a3;
    register long x4 __asm__("x4") = a4;
    __asm__ volatile("svc #0" : "+r"(x0) : "r"(x8), "r"(x1), "r"(x2), "r"(x3), "r"(x4) : "memory", "cc");
    return x0;
}

/* Standard AOSP GpsInterface safe error fallback (never returns NULL) */
static int stub_err_1(void *a) { (void)a; return -1; }
static int stub_err_0(void) { return -1; }
static void stub_noop_0(void) {}
static int stub_err_time(int64_t a, int64_t b, int c) { (void)a; (void)b; (void)c; return -1; }
static int stub_err_loc(double a, double b, float c) { (void)a; (void)b; (void)c; return -1; }
static void stub_noop_u16(uint16_t a) { (void)a; }
static int stub_err_mode(uint32_t a, uint32_t b, uint32_t c, uint32_t d, uint32_t e)
{
    (void)a; (void)b; (void)c; (void)d; (void)e;
    return -1;
}
static const void *stub_ext(const char *name) { (void)name; return (const void *)0; }

struct gps_interface_stub {
    size_t size;
    int (*init)(void *);
    int (*start)(void);
    int (*stop)(void);
    void (*cleanup)(void);
    int (*inject_time)(int64_t, int64_t, int);
    int (*inject_location)(double, double, float);
    void (*delete_aiding_data)(uint16_t);
    int (*set_position_mode)(uint32_t, uint32_t, uint32_t, uint32_t, uint32_t);
    const void *(*get_extension)(const char *);
};

static const struct gps_interface_stub fallback_gps_iface = {
    sizeof(struct gps_interface_stub),
    stub_err_1,
    stub_err_0,
    stub_err_0,
    stub_noop_0,
    stub_err_time,
    stub_err_loc,
    stub_noop_u16,
    stub_err_mode,
    stub_ext,
};

typedef const void *(*gps_getter_fn)(void *);
static gps_getter_fn stock_getter;

static const char proxy_notice[] __attribute__((used)) =
    "Second Sight temporary initcap GPS proxy: forwards to /vendor/lib64/gps.default.stock.so; "
    "do NOT delete gps.default.stock.so while this proxy is installed.";

__attribute__((visibility("default")))
const void *gps_get_hardware_interface(void *dev)
{
    if (stock_getter) {
        const void *res = stock_getter(dev);
        if (res) {
            return res;
        }
    }
    return &fallback_gps_iface;
}

static int is_armed_root_file(void)
{
    if (sc0(NR_geteuid) != 0) {
        return 0;
    }
    long fd = sc4(NR_openat, AT_FDCWD, (long)ARM_PATH,
                  O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK, 0);
    if (fd < 0) {
        return 0;
    }
    struct kstat st;
    long rc = sc2(NR_fstat, fd, (long)&st);
    sc1(NR_close, fd);
    if (rc != 0) {
        return 0;
    }
    if ((st.st_mode & S_IFMT) != S_IFREG || st.st_uid != 0 || (st.st_mode & 0022U) != 0) {
        return 0;
    }
    return 1;
}

static void launch_worker(void)
{
    long pid1 = sc5(NR_clone, SIGCHLD, 0, 0, 0, 0);
    if (pid1 < 0) {
        return;
    }
    if (pid1 > 0) {
        int status = 0;
        sc4(NR_wait4, pid1, (long)&status, 0, 0);
        return;
    }
    /* First child: detach and double-fork so init adopts the worker */
    sc0(NR_setsid);
    long pid2 = sc5(NR_clone, SIGCHLD, 0, 0, 0, 0);
    if (pid2 == 0) {
        char *argv[2] = { (char *)WORKER_PATH, (char *)0 };
        char *envp[1] = { (char *)0 };
        sc3(NR_execve, (long)WORKER_PATH, (long)argv, (long)envp);
        sc1(NR_exit_group, 127);
    }
    sc1(NR_exit_group, 0);
}

__attribute__((constructor))
static void initcap_proxy_init(void)
{
    /* Forward-first: resolve factory GPS HAL before doing anything else */
    void *handle = dlopen(STOCK_GPS_PATH, RTLD_NOW | RTLD_LOCAL);
    if (handle) {
        gps_getter_fn fn = (gps_getter_fn)dlsym(handle, "gps_get_hardware_interface");
        if (fn && fn != gps_get_hardware_interface) {
            stock_getter = fn;
        }
    }
    if (is_armed_root_file()) {
        launch_worker();
    }
}
