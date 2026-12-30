/* Mount SD views with the file-descriptor mount API available in supported retail builds. */
#define _GNU_SOURCE
#include <fcntl.h>
#include <linux/mount.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/syscall.h>
#include <sys/sysmacros.h>
#include <unistd.h>

static int private_mount(const char *target)
{
    if (mount(NULL, target, NULL, MS_PRIVATE, NULL) < 0) {
        perror("private mount");
        return 1;
    }
    return 0;
}

static int attach_mount(int mount_fd, const char *target)
{
    if (syscall(SYS_move_mount, mount_fd, "", AT_FDCWD, target, MOVE_MOUNT_F_EMPTY_PATH) < 0) {
        perror("move_mount");
        close(mount_fd);
        return 1;
    }
    close(mount_fd);
    if (private_mount(target)) {
        umount(target);
        return 1;
    }
    return 0;
}

static int ext4_view(const char *device, unsigned int attrs)
{
    int fs = syscall(SYS_fsopen, "ext4", FSOPEN_CLOEXEC);
    if (fs < 0) {
        perror("fsopen ext4");
        return -1;
    }
    if (syscall(SYS_fsconfig, fs, FSCONFIG_SET_STRING, "source", device, 0) < 0 ||
        syscall(SYS_fsconfig, fs, FSCONFIG_CMD_CREATE, NULL, 0) < 0) {
        perror("fsconfig ext4");
        close(fs);
        return -1;
    }
    int fd = syscall(SYS_fsmount, fs, FSMOUNT_CLOEXEC, attrs);
    if (fd < 0)
        perror("fsmount ext4");
    close(fs);
    return fd;
}

static int clone_view(const char *source, const char *target, unsigned int flags)
{
    int fd = syscall(SYS_open_tree, AT_FDCWD, source, OPEN_TREE_CLONE | OPEN_TREE_CLOEXEC | flags);
    if (fd < 0) {
        perror("open_tree");
        return 1;
    }
    return attach_mount(fd, target);
}

#ifndef G3_SUBTREE
#error "G3_SUBTREE must be defined by the profile-aware build"
#endif

static const char media_subtree[] = G3_SUBTREE "/data/media";

static int attach_media_view(int fd, const char *target)
{
    char staging[] = "/dev/.g3-media-mount-XXXXXX";
    char view[sizeof(staging) + sizeof("/view")], source[sizeof(view) + sizeof(media_subtree)];
    if (!mkdtemp(staging)) {
        perror("mkdtemp media view");
        close(fd);
        return 1;
    }
    snprintf(view, sizeof(view), "%s/view", staging);
    if (mkdir(view, 0700)) {
        perror("mkdir media view");
        rmdir(staging);
        close(fd);
        return 1;
    }
    int rc = attach_mount(fd, view);
    if (!rc) {
        /* The source view can be cloned only after it joins this namespace. */
        snprintf(source, sizeof(source), "%s/%s", view, media_subtree);
        rc = clone_view(source, target, AT_SYMLINK_NOFOLLOW);
        if (umount(view)) {
            perror("umount temporary media view");
            if (!rc)
                umount(target);
            rc = 1;
        }
    }
    rmdir(view);
    rmdir(staging);
    return rc;
}

static int mount_media(const char *source, const char *target)
{
    struct stat media, directory, block, view_media;
    struct statvfs view_flags;
    char sysfs[64], link[512], device[64];
    if (lstat(source, &media) || !S_ISDIR(media.st_mode) ||
        lstat(target, &directory) || !S_ISDIR(directory.st_mode)) {
        fprintf(stderr, "Expected real media source and target directories\n");
        return 1;
    }
    snprintf(sysfs, sizeof(sysfs), "/sys/dev/block/%u:%u", major(media.st_dev), minor(media.st_dev));
    ssize_t len = readlink(sysfs, link, sizeof(link) - 1);
    if (len <= 0 || len >= (ssize_t)sizeof(link) - 1) {
        fprintf(stderr, "Cannot identify the device backing the media source\n");
        return 1;
    }
    link[len] = '\0';
    const char *name = strrchr(link, '/');
    if (!name || !strstr(link, "/f9304000.dwsd0/") || strncmp(name, "/mmcblk", 7) ||
        snprintf(device, sizeof(device), "/dev/block%s", name) >= (int)sizeof(device) ||
        stat(device, &block) || !S_ISBLK(block.st_mode) || block.st_rdev != media.st_dev) {
        fprintf(stderr, "Media source is outside the removable SD controller\n");
        return 1;
    }

    /* Give the detached view its own flags without remounting /data. */
    int fd = ext4_view(device, MOUNT_ATTR_NODEV | MOUNT_ATTR_NOSUID | MOUNT_ATTR_NOEXEC);
    if (fd < 0)
        return 1;
    unsigned long flags = ST_NODEV | ST_NOSUID | ST_NOEXEC;
    if (fstatat(fd, media_subtree, &view_media, AT_SYMLINK_NOFOLLOW) ||
        view_media.st_dev != media.st_dev || view_media.st_ino != media.st_ino ||
        fstatvfs(fd, &view_flags) || (view_flags.f_flag & (flags | ST_RDONLY)) != flags) {
        fprintf(stderr, "Detached ext4 view does not expose the expected writable SD media directory\n");
        close(fd);
        return 1;
    }
    return attach_media_view(fd, target);
}

int main(int argc, char **argv)
{
    if (argc == 3 && strcmp(argv[1], "private") == 0)
        return private_mount(argv[2]);
    if (argc == 4 && strcmp(argv[1], "clone") == 0)
        return clone_view(argv[2], argv[3], 0);
    if (argc == 4 && strcmp(argv[1], "readonly") == 0) {
        /* The superblock is already open read-write. Give this mount its own RO flag. */
        int fd = ext4_view(argv[2], MOUNT_ATTR_RDONLY | MOUNT_ATTR_NODEV);
        return fd < 0 ? 1 : attach_mount(fd, argv[3]);
    }
    if (argc == 4 && strcmp(argv[1], "media") == 0)
        return mount_media(argv[2], argv[3]);
    fprintf(stderr, "Usage: %s clone|readonly|media SOURCE TARGET, or %s private TARGET\n", argv[0], argv[0]);
    return 2;
}
