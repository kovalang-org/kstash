// The OS calls std lacks: read-only shared mappings of the index and segments (`src/osdisk`). Each wrapper returns
// `-errno` on failure, so no call reads `errno` (a macro) separately. `memcpy` (`string.h`) is the one call that
// isn't the OS's: std can't copy from a pointer into a slice without allocating.
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

// An fd open to read `path`, or -errno. `open` is variadic in C; this fixes its flags: not inherited across exec;
// never waits for a writer (a FIFO); a link at `path` fails with ELOOP instead of being followed.
static inline int kstash_open_ro(const char *path) {
    int fd = open(path, O_RDONLY | O_CLOEXEC | O_NONBLOCK | O_NOFOLLOW);
    return fd < 0 ? -errno : fd;
}

// The size of the file open at `fd`, or -errno; -ENOENT if it isn't a regular file (`S_ISREG` is a macro).
static inline int64_t kstash_fd_size(int fd) {
    struct stat st;
    if (fstat(fd, &st) != 0) return -errno;
    if (!S_ISREG(st.st_mode)) return -ENOENT;
    return (int64_t)st.st_size;
}

// Maps `len` bytes of `fd` from offset 0, read-only and shared, into `*base`; 0, or -errno (`MAP_FAILED` is a macro).
static inline int kstash_map_ro(int fd, size_t len, const uint8_t **base) {
    void *p = mmap(NULL, len, PROT_READ, MAP_SHARED, fd, 0);
    if (p == MAP_FAILED) return -errno;
    *base = p;
    return 0;
}
