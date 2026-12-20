/* Preserve stock xattrs that the stock cp drops. */
#include <errno.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/xattr.h>

static int match_xattr(const char *source, const char *root, const char *name, int copy, int optional)
{
    char destination[256];
    unsigned char stock_value[256];
    unsigned char sd_value[256];
    int path_length = snprintf(destination, sizeof(destination), "%s%s", root, source);
    if (path_length < 0 || (size_t)path_length >= sizeof(destination))
        return 1;

    ssize_t stock_length = lgetxattr(source, name, stock_value, sizeof(stock_value));
    if (stock_length < 0 && errno == ENODATA && optional) {
        ssize_t sd_check = lgetxattr(destination, name, sd_value, sizeof(sd_value));
        if (sd_check < 0 && errno == ENODATA) {
            printf("%s %s absent on both stock and SD (ok)\n", source, name);
            return 0;
        }
        fprintf(stderr, "%s unexpectedly present on %s\n", name, destination);
        return 1;
    }
    if (stock_length <= 0) {
        fprintf(stderr, "Cannot read %s on %s: %s\n", name, source,
                stock_length < 0 ? strerror(errno) : "empty value");
        return 1;
    }
    if (copy && lsetxattr(destination, name, stock_value, (size_t)stock_length, 0) != 0) {
        fprintf(stderr, "Cannot set %s on %s: %s\n", name, destination, strerror(errno));
        return 1;
    }
    ssize_t sd_length = lgetxattr(destination, name, sd_value, sizeof(sd_value));
    if (stock_length != sd_length || memcmp(stock_value, sd_value, (size_t)stock_length) != 0) {
        fprintf(stderr, "%s differs on %s\n", name, destination);
        return 1;
    }
    printf("%s %s verified (%zd bytes)\n", source, name, stock_length);
    return 0;
}

int main(int argc, char **argv)
{
    const char prefix[] = "/dev/g3-android-stage/card/.g3-android-";
    if (argc != 3 || (strcmp(argv[1], "--copy") && strcmp(argv[1], "--check"))) {
        fprintf(stderr, "Usage: %s --copy|--check STAGED_ROOT\n", argv[0]);
        return 2;
    }
    struct stat root_info;
    if (strncmp(argv[2], prefix, sizeof(prefix) - 1) != 0 ||
        strchr(argv[2] + sizeof(prefix) - 1, '/') ||
        lstat(argv[2], &root_info) || !S_ISDIR(root_info.st_mode)) {
        fputs("Expected an Android staging directory on G3ROOT\n", stderr);
        return 2;
    }
    int copy = strcmp(argv[1], "--copy") == 0;
    return match_xattr("/system/bin/logd", argv[2], "security.capability", copy, 0) ||
           match_xattr("/vendor", argv[2], "security.restorecon_last", copy, 1);
}
