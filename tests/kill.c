// Linker wrappers for the targeted crash loop only. Count successful creates, locks,
// mutations and syncs, not elapsed time: the kernel has completed the call, and the store
// hasn't taken its next step. The control run (target 0) reports the sequence.
#define _GNU_SOURCE
#include <fcntl.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

static int target = -1, steps;
static char trace[1024];

void arm(int nth) { target = nth; }
const char *points(void) { return trace; }

static void after(char op) {
    if (target < 0) return;
    if (steps == (int)sizeof(trace) - 1) abort(); // never silently truncate a control run
    trace[steps++] = op;
    if (steps == target) {
        // The parent checks this prefix: an unrelated SIGKILL isn't a test kill.
        if (write(STDOUT_FILENO, trace, steps) != steps) abort();
        kill(getpid(), SIGKILL);
    }
}

int __real_open(const char *, int, ...);
int __real_openat(int, const char *, int, ...);

int __wrap_open(const char *path, int flags, ...) {
    if (!(flags & O_CREAT)) return __real_open(path, flags);
    va_list args;
    va_start(args, flags);
    int fd = __real_open(path, flags, va_arg(args, mode_t));
    va_end(args);
    if (fd >= 0) after(flags & O_EXCL ? 'C' : 'L');
    return fd;
}

int __wrap_openat(int dir, const char *path, int flags, ...) {
    if (!(flags & O_CREAT)) return __real_openat(dir, path, flags);
    va_list args;
    va_start(args, flags);
    int fd = __real_openat(dir, path, flags, va_arg(args, mode_t));
    va_end(args);
    if (fd >= 0) after(flags & O_EXCL ? 'C' : 'L');
    return fd;
}

#define WRAP(type, name, params, args, op)         \
    type __real_##name params;                     \
    type __wrap_##name params {                    \
        type result = __real_##name args;          \
        if (result >= 0) after(op);                \
        return result;                             \
    }

WRAP(ssize_t, pwrite, (int f, const void *p, size_t n, off_t off), (f, p, n, off), 'W')
WRAP(int, ftruncate, (int f, off_t n), (f, n), 'G')
WRAP(int, fsync, (int f), (f), 'S')
WRAP(int, rename, (const char *a, const char *b), (a, b), 'R')
WRAP(int, unlink, (const char *path), (path), 'U')
WRAP(int, mkdir, (const char *path, mode_t mode), (path, mode), 'M')
WRAP(int, rmdir, (const char *path), (path), 'D')
WRAP(int, flock, (int f, int op), (f, op), op == LOCK_UN ? 'F' : 'A')
