// A batch of two fixed inputs. Run twice with the same directory: cold, then warm.
#include "kstash.h"
#include <inttypes.h>
#include <stdio.h>
#include <string.h>

// SHA-256 of "upper-v1:hello" and "upper-v1:". Include the operation and its version in the hash.
static const uint8_t keys[] = {
    0xb0, 0xfb, 0x94, 0x75, 0xd6, 0x44, 0xa1, 0x0f, 0x72, 0xc2, 0x0c, 0x0e, 0xff, 0x8c, 0x6c, 0x90,
    0x06, 0x90, 0x08, 0x9d, 0x96, 0x57, 0xcd, 0xd7, 0xeb, 0x3d, 0xf2, 0xfb, 0x5c, 0x7f, 0x2b, 0xf3,
    0xed, 0x5a, 0xc1, 0xf7, 0x32, 0xcf, 0xc7, 0x8f, 0x1e, 0x15, 0x9f, 0xfc, 0xaa, 0x6b, 0xf0, 0x7d,
    0x15, 0x98, 0xe1, 0xef, 0x74, 0x07, 0xc7, 0x4c, 0x89, 0x58, 0x2f, 0xd0, 0x8b, 0x1b, 0x59, 0x78,
};
static const uint8_t values[] = "HELLO"; // packed outputs: "HELLO", ""
static const uint32_t sizes[] = {5, 0};
static uint8_t out[KSTASH_MAX_VALUE];

static int batch(Kstash *s) {
    size_t expected = 0;
    for (size_t first = 0; first < 2;) {
        uint32_t lens[2];
        int64_t n = kstash_get_many(s, keys + first * 32, (2 - first) * 32, out, sizeof out, lens, 2);
        if (n <= 0) return 1;
        size_t used = 0;
        for (int64_t i = 0; i < n; ++i) {
            if (lens[i] != KSTASH_MISS) { // a zero length is a hit
                if (lens[i] != sizes[first + i] || memcmp(out + used, values + expected, lens[i])) return 1;
                used += lens[i];
            }
            expected += sizes[first + i];
        }
        first += n; // retry any unanswered suffix with a fresh buffer
    }
    KstashStats stats;
    kstash_stats(s, &stats);
    printf("hits=%" PRIu64 " misses=%" PRIu64 "\n", stats.hits, stats.misses);
    // Publish both for simplicity. Already-present keys are skipped.
    if (stats.misses && kstash_put_many(s, keys, sizeof keys, values, sizeof values - 1, sizes, 2) != KSTASH_OK)
        return 1;
    return 0;
}

int main(int argc, char **argv) {
    if (argc != 2) return 1;
    int32_t status;
    Kstash *s = kstash_open(argv[1], strlen(argv[1]), (KstashOptions){0}, &status);
    if (!s) {
        fprintf(stderr, "kstash_open: %" PRId32 "\n", status);
        return 1;
    }
    int result = batch(s);
    kstash_close(s);
    return result;
}
