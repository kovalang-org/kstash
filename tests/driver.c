// One store process for the real-OS suites. No shared oracle: for every hit, in every
// process, check both the length and every byte against value(key).
#include "kstash.h"
#include <inttypes.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

void arm(int nth);
const char *points(void);

enum { BATCH = 256, MAX_LEN = 1023 };
static uint8_t keys[BATCH * 32], values[BATCH * MAX_LEN], out[KSTASH_MAX_VALUE];
static uint32_t lens[BATCH];
static uint64_t lookups, hits, payload, opens, busy;

static void fail(const char *op, int64_t status) {
    fprintf(stderr, "%s: %" PRId64 "\n", op, status);
    exit(1);
}

// SplitMix64. The first word carries the unique id; the other words
// and the value are pseudo-random. Include empty and unaligned values.
static uint64_t next(uint64_t *seed) {
    uint64_t x = (*seed += UINT64_C(0x9e3779b97f4a7c15));
    x = (x ^ (x >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
    x = (x ^ (x >> 27)) * UINT64_C(0x94d049bb133111eb);
    return x ^ (x >> 31);
}

static void make_keys(unsigned first, unsigned n) {
    for (unsigned i = 0; i < n; ++i) {
        uint64_t seed = first + i, words[4];
        words[0] = seed;
        for (int j = 1; j < 4; ++j) words[j] = next(&seed);
        memcpy(keys + 32 * i, words, 32);
    }
}

static uint32_t value(const uint8_t *key, uint8_t *dest) {
    uint64_t seed;
    memcpy(&seed, key + 24, 8);
    uint32_t len = next(&seed) & MAX_LEN;
    for (unsigned i = 0; i < len; i += 8) {
        uint64_t word = next(&seed);
        memcpy(dest + i, &word, len - i < 8 ? len - i : 8);
    }
    return len;
}

static void put(Kstash *s, unsigned first, unsigned n) {
    make_keys(first, n);
    size_t used = 0;
    for (unsigned i = 0; i < n; ++i) {
        lens[i] = value(keys + 32 * i, values + used);
        used += lens[i];
    }
    int status = kstash_put_many(s, keys, n * 32, values, used, lens, n);
    if (status == KSTASH_ERR_BUSY) ++busy; // a put may be dropped (§1)
    else if (status != KSTASH_OK) fail("put_many", status);
    else payload += used;
}

static void check(Kstash *s, unsigned first, unsigned n) {
    make_keys(first, n);
    for (unsigned start = 0; start < n;) {
        // Even a corrupt slot can advertise MAX_VALUE: retry an unanswered suffix.
        int64_t done = kstash_get_many(s, keys + start * 32, (n - start) * 32,
                                       out, sizeof(out), lens, n - start);
        if (done <= 0 || done > n - start) fail("get_many", done);
        size_t used = 0;
        for (unsigned i = 0; i < done; ++i) {
            unsigned id = first + start + i;
            if (lens[i] == KSTASH_MISS) continue;
            uint32_t expected = value(keys + (start + i) * 32, values);
            if (lens[i] != expected || expected > sizeof(out) - used ||
                memcmp(values, out + used, expected)) {
                fprintf(stderr, "wrong read: key=%u len=%u expected=%u\n", id, lens[i], expected);
                exit(2);
            }
            used += expected;
            ++hits;
        }
        lookups += done;
        start += done;
    }
}

static Kstash *open_store(const char *path, KstashOptions opts) {
    int32_t status;
    Kstash *s = kstash_open(path, strlen(path), opts, &status);
    if (!s || status != KSTASH_OK) fail("open", status);
    ++opens;
    return s;
}

// DIR MiB MODE FIRST COUNT [N]: put, scan (each key a right hit or a miss),
// reader (scan until stdin closes; reopen: a fresh handle every 16
// batches), edit (scan the COUNT keys below FIRST, put FIRST: an edit build).
// N > 0: SIGKILL right after the N-th write-path call (kill.c); N = 0: only
// report the sequence of calls.
int main(int argc, char **argv) {
    if (argc != 6 && argc != 7) return 1;
    alarm(300); // A hang (a FIFO at a store name) is a crash: SIGALRM.
    const char *mode = argv[3];
    unsigned first = strtoul(argv[4], NULL, 10), count = strtoul(argv[5], NULL, 10);
    bool write = !strcmp(mode, "put");
    bool reopen = !strcmp(mode, "reopen"), loop = reopen || !strcmp(mode, "reader");
    bool edit = !strcmp(mode, "edit");
    if (!write && !loop && !edit && strcmp(mode, "scan")) return 1;
    KstashOptions opts = {.budget = strtoull(argv[2], NULL, 10) << 20};
    if (argc == 7) {
        opts.flags = KSTASH_SYNC_SEAL; // include the optional sync on each roll
        arm(atoi(argv[6])); // before open: include directory creation
    }
    Kstash *s = open_store(argv[1], opts);
    struct pollfd stop = {.fd = STDIN_FILENO, .events = POLLIN};
    unsigned pos = 0, batches = 0;
    do {
        if (reopen && ++batches % 16 == 0) {
            kstash_close(s);
            s = open_store(argv[1], opts);
        }
        unsigned n = count - pos < BATCH ? count - pos : BATCH;
        if (write) put(s, first + pos, n);
        else check(s, (edit ? first - count : first) + pos, n);
        pos += n;
        if (loop && pos == count) pos = 0;
    } while (loop ? poll(&stop, 1, 0) == 0 : pos < count);
    if (edit) put(s, first, 1);
    KstashStats st;
    kstash_stats(s, &st);
    kstash_close(s);
    printf("{\"gets\":%" PRIu64 ",\"hits\":%" PRIu64 ",\"opens\":%" PRIu64
           ",\"payload\":%" PRIu64 ",\"busy\":%" PRIu64 ",\"written\":%" PRIu64 ",\"dropped\":%" PRIu64
           ",\"rolls\":%" PRIu64 ",\"evicted\":%" PRIu64 ",\"rebuilds\":%" PRIu64
           ",\"wipes\":%" PRIu64 ",\"locked_ns\":%" PRIu64 ",\"points\":\"%s\"}\n",
           lookups, hits, opens, payload, busy, st.written, st.dropped, st.rolls, st.evicted,
           st.rebuilds, st.wipes, st.locked_ns, points());
    return 0;
}
