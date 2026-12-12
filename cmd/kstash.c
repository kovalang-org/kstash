// Inspect versions without opening a store: kstash_open would create the current version,
// and kstash_stats counts operations on one handle, not files on disk.
#define _POSIX_C_SOURCE 200809L
#ifdef __APPLE__
#define _DARWIN_C_SOURCE 1
#endif
#include "kstash.h"
#include <dirent.h>
#include <err.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <stdio.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

// Canonical unsigned decimal only (DESIGN.md §2), including for command-line arguments.
static bool decimal(const char *s, uint64_t max) {
    if (!*s || (*s == '0' && s[1])) return false;
    uint64_t n = 0;
    for (; *s; ++s) {
        unsigned digit = *s - '0';
        if (digit > 9 || n > (max - digit) / 10) return false;
        n = n * 10 + digit;
    }
    return true;
}

static bool version(const char *s) {
    return s[0] == 'v' && decimal(s + 1, UINT32_MAX);
}

static const char *next(DIR *dir) {
    for (;;) {
        errno = 0;
        struct dirent *e = readdir(dir);
        if (!e) {
            if (errno) err(1, "readdir");
            return NULL;
        }
        if (strcmp(e->d_name, ".") && strcmp(e->d_name, "..")) return e->d_name;
    }
}

static int open_dir(int parent, const char *name) {
    return openat(parent, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
}

// O_NOFOLLOW on the whole path would still follow intermediate links and a link before a trailing slash.
static int open_root(char *path) {
    if (!*path) errx(1, "empty path");
    int fd = open_dir(AT_FDCWD, *path == '/' ? "/" : ".");
    if (fd < 0) err(1, "%s", path);
    char *rest;
    for (char *part = strtok_r(path, "/", &rest); part; part = strtok_r(NULL, "/", &rest)) {
        int child = open_dir(fd, part);
        if (child < 0) err(1, "%s", part);
        close(fd);
        fd = child;
    }
    return fd;
}

static DIR *entries(int fd) {
    DIR *dir = fdopendir(fd);
    if (!dir) err(1, "fdopendir");
    return dir;
}

struct stats {
    uint64_t segments, indexes, bytes, foreign;
};

// No recursion, no links, no interpretation of another version's file contents.
static struct stats scan(DIR *dir, bool deleting) {
    struct stats s = {0};
    int fd = dirfd(dir);
    const char *name;
    while ((name = next(dir))) {
        struct stat st;
        if (fstatat(fd, name, &st, AT_SYMLINK_NOFOLLOW)) {
            if (!deleting && errno == ENOENT) continue; // raced a roll
            err(1, "%s", name);
        }
        bool lock = !strcmp(name, "write.lock");
        bool seg = !strncmp(name, "seg.", 4) && decimal(name + 4, UINT64_MAX);
        bool index = !strncmp(name, "index.", 6) && decimal(name + 6, UINT64_MAX);
        if (!S_ISREG(st.st_mode) || st.st_nlink != 1 || (lock && st.st_size != 0) ||
            !(lock || seg || index || !strcmp(name, "manifest") || !strcmp(name, "manifest.tmp"))) {
            ++s.foreign;
            continue;
        }
        s.segments += seg;
        s.indexes += index;
        if (UINT64_MAX - s.bytes < (uint64_t)st.st_size) errx(1, "byte count overflow");
        s.bytes += st.st_size;
        if (deleting && !lock && unlinkat(fd, name, 0)) err(1, "%s", name);
    }
    return s;
}

static void list(DIR *root, const char *current) {
    const char *name;
    while ((name = next(root))) {
        if (!version(name)) continue;
        int fd = open_dir(dirfd(root), name);
        if (fd < 0) {
            if (errno == ENOENT || errno == ENOTDIR || errno == ELOOP) continue;
            err(1, "%s", name);
        }
        DIR *dir = entries(fd);
        struct stats s = scan(dir, false);
        closedir(dir);
        if (printf("%s%s segments=%" PRIu64 " indexes=%" PRIu64 " bytes=%" PRIu64 " foreign=%" PRIu64 "\n",
                   name, !strcmp(name, current) ? " current" : "", s.segments, s.indexes, s.bytes, s.foreign) < 0)
            err(1, "stdout");
    }
    if (fflush(stdout)) err(1, "stdout");
}

static void require_clean(DIR *dir, const char *name) {
    if (scan(dir, false).foreign) errx(1, "%s: foreign entries", name);
    rewinddir(dir);
}

static bool same_file(const struct stat *a, const struct stat *b) {
    return a->st_dev == b->st_dev && a->st_ino == b->st_ino;
}

static void remove_version(int root, const char *name, const char *current) {
    if (!version(name)) errx(1, "expected a version name like v2");
    if (!strcmp(name, current)) errx(1, "%s is the current version", name);
    int fd = open_dir(root, name);
    if (fd < 0) err(1, "%s", name);
    // Neither the current directory nor its lock may depend on a path through the retired version.
    int live = open_dir(root, current);
    if (live >= 0) {
        struct stat a, b;
        if (fstat(fd, &a) || fstat(live, &b)) err(1, "fstat");
        if (same_file(&a, &b)) errx(1, "%s aliases the current version", name);
        if (fstatat(live, "write.lock", &b, AT_SYMLINK_NOFOLLOW) == 0) {
            if (S_ISLNK(b.st_mode)) errx(1, "%s/write.lock is a symlink", current);
        } else if (errno != ENOENT) err(1, "%s/write.lock", current);
        close(live);
    } else if (errno != ENOENT) err(1, "%s", current);

    // Don't open a foreign lock or create one in a foreign directory. Recheck under the lock.
    DIR *dir = entries(fd);
    require_clean(dir, name);
    int lock = openat(fd, "write.lock", O_RDWR | O_CREAT | O_NOFOLLOW | O_NONBLOCK, 0600);
    if (lock < 0) err(1, "write.lock");
    if (flock(lock, LOCK_EX | LOCK_NB)) err(1, "%s: cannot lock writer", name);
    // A competing removal could have unlinked this lock between open and flock.
    struct stat held, st;
    if (fstat(lock, &held) || fstatat(fd, "write.lock", &st, AT_SYMLINK_NOFOLLOW)) err(1, "write.lock");
    if (!same_file(&held, &st)) errx(1, "%s: writer lock replaced", name);
    require_clean(dir, name);
    scan(dir, true);
    // Keep the lock name until all data is gone. Never truncate even an obsolete mapping.
    if (unlinkat(fd, "write.lock", 0) || unlinkat(root, name, AT_REMOVEDIR)) err(1, "%s", name);
    closedir(dir);
    close(lock);
}

int main(int argc, char **argv) {
    bool listing = argc == 3 && !strcmp(argv[1], "list");
    if (!listing && !(argc == 4 && !strcmp(argv[1], "remove")))
        errx(2, "usage: kstash list PATH | kstash remove PATH VERSION");
    char current[16];
    snprintf(current, sizeof current, "v%" PRIu32, KSTASH_FORMAT_VERSION);
    DIR *root = entries(open_root(argv[2]));
    if (listing) list(root, current);
    else remove_version(dirfd(root), argv[3], current);
    closedir(root);
    return 0;
}
