// Each process checks the previous one's bytes before putting, then checks again after the put.
#define _POSIX_C_SOURCE 200809L
#include "kstash.h"
#include <assert.h>
#include <string.h>
#include <sys/stat.h>

static const uint8_t keys[4 * 32] = {[31] = 1, [63] = 2, [95] = 3, [127] = 4};
static const uint8_t values[] = {0, 0xff, 1, 2, 0, 3};
static const uint32_t lengths[] = {2, 0, 4};

static void check(Kstash *s, int fresh) {
    uint8_t out[sizeof values];
    uint32_t lens[4];
    assert(kstash_get_many(s, keys, sizeof keys, out, sizeof out, lens, 4) == 4);
    for (int i = 0; i < 4; i++)
        assert(lens[i] == (fresh || i == 3 ? KSTASH_MISS : lengths[i]));
    if (!fresh)
        assert(memcmp(out, values, sizeof out) == 0);
}

int main(int argc, char **argv) {
    assert(argc == 3);
    const char *path = argv[1];
    int fresh = strcmp(argv[2], "fresh") == 0;
    int32_t status;
    KstashOptions opts = {0};
    assert(!kstash_open(path, strlen(path) + 1, opts, &status) && status == KSTASH_ERR_ARG);
    opts.budget = 1;
    assert(!kstash_open(path, strlen(path), opts, &status) && status == KSTASH_ERR_ARG);
    struct stat st;
    assert(!fresh || stat(path, &st) != 0); // a refused open creates nothing
    opts.budget = 0;
    Kstash *s = kstash_open(path, strlen(path), opts, &status);
    assert(s && status == KSTASH_OK);
    check(s, fresh);
    assert(kstash_put_many(s, keys, 96, values, sizeof values - 1, lengths, 3) == KSTASH_ERR_ARG);
    assert(kstash_put_many(s, keys, 96, values, sizeof values, lengths, 3) == KSTASH_OK);
    assert(kstash_put_many(s, NULL, 0, NULL, 0, NULL, 0) == KSTASH_OK); // NULL is fine for an empty buffer
    assert(kstash_get_many(s, NULL, 0, NULL, 0, NULL, 0) == 0);
    check(s, 0);

    uint32_t lens[4];
    uint8_t out[2];
    assert(kstash_get_many(s, keys, 31, out, sizeof out, lens, 4) == KSTASH_ERR_ARG);
    assert(kstash_get_many(s, keys, sizeof keys, out, sizeof out, lens, 4) == 2);
    assert(lens[0] == 2 && lens[1] == 0 && memcmp(out, values, 2) == 0);
    KstashStats stats;
    kstash_stats(s, &stats);
    assert(stats.gets == 10 && stats.hits == (fresh ? 5 : 8) && stats.misses == 10 - stats.hits);
    assert(stats.written == (fresh ? 3 : 0) && stats.present == 3 - stats.written);
    assert(!stats.verify_failures && !stats.dropped && !stats.too_large);
    kstash_close(s);
    kstash_close(NULL);
}
