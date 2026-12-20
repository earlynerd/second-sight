/* Stop the stock wireless microphone SPI transfer (verified across supported builds). */
#define _GNU_SOURCE
#include <fcntl.h>
#include <stdio.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <unistd.h>

int main(void)
{
    static const char device[] = "/dev/slave_nrf52810_rx";
    /* The stock ioctl dispatch calls read_msg_stop and hw_disable. */
    const unsigned long stop_spi = _IO('A', 0x10);
    struct stat info;
    int fd = open(device, O_RDWR | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) {
        perror(device);
        return 1;
    }
    if (fstat(fd, &info) < 0 || !S_ISCHR(info.st_mode) ||
        major(info.st_rdev) != 156 || minor(info.st_rdev) != 0) {
        fprintf(stderr, "Unexpected wireless microphone device\n");
        close(fd);
        return 1;
    }
    if (ioctl(fd, stop_spi, 0) < 0) {
        perror("Stock wireless microphone SPI stop");
        close(fd);
        return 1;
    }
    if (close(fd) < 0) {
        perror("Close wireless microphone device");
        return 1;
    }
    return 0;
}
