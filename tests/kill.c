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

// GNU ld redirects references with --wrap. On macOS this file is a separate dylib:
// dyld redirects calls from the executable (including libkstash.a), not from here.
#ifdef __APPLE__
#define REAL(name) name
#define INTERPOSE(name)                                                     \
    __attribute__((used, section("__DATA,__interpose")))                     \
    static const struct { const void *replacement, *original; } hook_##name = \
        { __wrap_##name, name };
#else
#define REAL(name) __real_##name
#define INTERPOSE(name)
int __real_open(const char *, int, ...);
int __real_openat(int, const char *, int, ...);
#endif

// Darwin's mode_t is unsigned short, promoted to int in a variadic call.
typedef __typeof__(+(mode_t)0) mode_arg;

int __wrap_open(const char *path, int flags, ...) {
    if (!(flags & O_CREAT)) return REAL(open)(path, flags);
    va_list args;
    va_start(args, flags);
    int fd = REAL(open)(path, flags, va_arg(args, mode_arg));
    va_end(args);
    if (fd >= 0) after(flags & O_EXCL ? 'C' : 'L');
    return fd;
}

int __wrap_openat(int dir, const char *path, int flags, ...) {
    if (!(flags & O_CREAT)) return REAL(openat)(dir, path, flags);
    va_list args;
    va_start(args, flags);
    int fd = REAL(openat)(dir, path, flags, va_arg(args, mode_arg));
    va_end(args);
    if (fd >= 0) after(flags & O_EXCL ? 'C' : 'L');
    return fd;
}

INTERPOSE(open)
INTERPOSE(openat)

#define WRAP(type, name, params, args, op)         \
    type REAL(name) params;                        \
    type __wrap_##name params {                    \
        type result = REAL(name) args;             \
        if (result >= 0) after(op);                \
        return result;                             \
    }                                              \
    INTERPOSE(name)

WRAP(ssize_t, pwrite, (int f, const void *p, size_t n, off_t off), (f, p, n, off), 'W')
WRAP(int, ftruncate, (int f, off_t n), (f, n), 'G')
#ifdef __APPLE__
// Count only full syncs on APFS. Forward the other fcntls used by the driver and
// runtime with their actual argument types; fail on an unknown variadic signature.
static int __wrap_fcntl(int fd, int cmd, ...) {
    if (cmd == F_FULLFSYNC) {
        int result = fcntl(fd, cmd);
        if (result == 0) after('S');
        return result;
    }
    if (cmd == F_GETFD || cmd == F_GETFL) return fcntl(fd, cmd);
    va_list args;
    va_start(args, cmd);
    int result;
    if (cmd == F_SETFD || cmd == F_SETFL) result = fcntl(fd, cmd, va_arg(args, int));
    else if (cmd == F_GETPATH) result = fcntl(fd, cmd, va_arg(args, char *));
    else abort();
    va_end(args);
    return result;
}
INTERPOSE(fcntl)
#else
WRAP(int, fsync, (int f), (f), 'S')
#endif
WRAP(int, rename, (const char *a, const char *b), (a, b), 'R')
WRAP(int, unlink, (const char *path), (path), 'U')
WRAP(int, mkdir, (const char *path, mode_t mode), (path, mode), 'M')
WRAP(int, rmdir, (const char *path), (path), 'D')
WRAP(int, flock, (int f, int op), (f, op), op == LOCK_UN ? 'F' : 'A')
