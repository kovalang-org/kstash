// Synthetic cold publishes. Time only the C calls, not setup, open or close.
#define _POSIX_C_SOURCE 200809L
#include "kstash.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static const struct { unsigned records, large; } rows[] = {
    {419, 1}, {1801, 1}, {3327, 5}, {9518, 19},
};

static double cpu(void) {
    struct timespec t;
    if (clock_gettime(CLOCK_PROCESS_CPUTIME_ID, &t)) abort();
    return t.tv_sec * 1e6 + t.tv_nsec * .001;
}

static Kstash *open_store(const char *path) {
    int32_t status;
    KstashOptions opts = {.budget = 1u << 30, .lock_timeout_ms = 50};
    Kstash *s = kstash_open(path, strlen(path), opts, &status);
    if (!s) abort();
    return s;
}

static void replay(const char *path, unsigned n, unsigned large, int append, int small) {
    enum { seed = 4096 };
    uint8_t (*keys)[32] = calloc(n + seed, 32);
    uint32_t *lens = malloc((n + seed) * sizeof(*lens));
    if (!keys || !lens) abort();
    size_t bytes = 0;
    for (unsigned i = 0; i < n + seed; i++) {
        memcpy(keys[i], &i, sizeof(i));
        if (i >= n) {
            lens[i] = 64;
            continue;
        }
        // Mostly sub-KiB, a longer tail and evenly spaced maximum-size records.
        lens[i] = (i + 1) * large / n != i * large / n ? KSTASH_MAX_VALUE :
            32 + i * 443 % 896 + (i % 16 == 0 ? 8192 : 0);
        bytes += lens[i];
    }
    uint8_t *values = malloc(bytes);
    if (!values) abort();
    memset(values, 0x5a, bytes);
    if (append) {
        Kstash *s = open_store(path);
        if (kstash_put_many(s, keys[n], seed * 32, values, seed * 64, lens + n, seed)) abort();
        kstash_close(s);
    }
    Kstash *s = open_store(path);
    unsigned calls = 0;
    size_t off = 0;
    double us = 0;
    for (unsigned i = 0; i < n;) {
        size_t len = 0;
        unsigned j = i;
        while (j < n && j - i < 4096 && len + lens[j] <= 3 * KSTASH_MAX_VALUE)
            len += lens[j++];
        // Keep call boundaries fixed to measure the cost independent of payload size.
        if (small) {
            for (unsigned k = i; k < j; k++) lens[k] = 64;
            len = (j - i) * 64;
        }
        double start = cpu();
        int rc = kstash_put_many(s, keys[i], (j - i) * 32, values + off, len, lens + i, j - i);
        us += cpu() - start;
        if (rc) abort();
        off += len;
        calls++;
        i = j;
    }
    KstashStats stats;
    kstash_stats(s, &stats);
    assert(stats.written == n && !stats.rolls && !stats.rebuilds);
    printf("%u %s %u %zu %.0f %.3f %.3f %.3f\n", n, append ? "append" : "fresh",
           calls, off, us, us / n, stats.lock_wait_ns * .001 / n, stats.locked_ns * .001 / n);
    kstash_close(s);
    free(values);
    free(lens);
    free(keys);
}

int main(int argc, char **argv) {
    if (argc == 4 && (!strcmp(argv[3], "fresh") || !strcmp(argv[3], "append"))) {
        for (size_t i = 0; i < sizeof(rows) / sizeof(rows[0]); i++) {
            if (strtoul(argv[2], NULL, 10) == rows[i].records) {
                replay(argv[1], rows[i].records, rows[i].large, !strcmp(argv[3], "append"),
                       getenv("SMALL") != NULL);
                return 0;
            }
        }
    }
    fprintf(stderr, "usage: replay EMPTY_DIR 419|1801|3327|9518 fresh|append\n");
    return 1;
}
