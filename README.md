# kstash

kstash is an embedded cache for compiler outputs, shaders, bytecode and other data you can recompute.
Many short-lived processes on one machine can share a directory. There is no daemon. The store is written in
[Kova](https://github.com/kovalang-org/kova) and ships as a C library.

Use it when **a miss costs time, but a wrong hit breaks the result**. Hash *all* inputs, including dependencies,
settings, target and producer version, into a 32-byte key. A key must name the same bytes forever. A put for a
key already present does not replace its value.

Don't use it for the only copy of anything, mutable state, transactions, ordered queries or cross-machine
sharing. There are no deletes, range scans or snapshots. Use a trusted local directory: checksums detect
accidental damage, not forged cache entries. This assumes no checksum collision and no values crafted to
contain valid cache records that a recovery scan could mistake for entries ([verification](DESIGN.md#8-checksum)).

## Build

[Verified platforms](DESIGN.md#platform-verification): Linux x86-64 (4 KiB pages), Linux arm64 (4 and
16 KiB pages) and macOS arm64 (16 KiB pages).

Build natively with a Kova compiler that supports C exports (tested with `e3cc604db`) and a C compiler.
Linux needs glibc 2.34 or later. On macOS, install Apple's command-line tools.
Set `KOVA` to the compiler executable (e.g. `export KOVA="$(command -v kova)"` if it's on `PATH`),
or link `.kova` to its installation directory.

```sh
tools/kova build --release
k=kova-out/release
cc -std=c11 -O2 -I"$k" cmd/kstash.c -o "$k/kstash"
cc -std=c11 -I"$k" examples/c/main.c "$k/libkstash.a" -lm -o "$k/example"
"$k/example" ./cache
"$k/example" ./cache    # same two keys, now warm
```

The build writes `kstash.h`, `libkstash.a` and a shared library (`libkstash.so` on Linux, `libkstash.dylib`
on macOS) under `kova-out/release/`. Use the matching header; link the archive with `-lm` or link the shared
library. See the [C example](examples/c/main.c) and [Zig binding](examples/zig/kstash.zig).

## C API

Here `derive` computes at most `KSTASH_MAX_VALUE` bytes into the caller's buffer. The application supplies the
key and inputs. A failed cache open or publish need not fail the build.

```c
#include "kstash.h"
#include <string.h>

uint32_t derive(const void *inputs, uint8_t *out);

uint32_t cached(const char *path, const uint8_t key[32], const void *inputs,
                uint8_t out[KSTASH_MAX_VALUE]) {
    int32_t status;
    Kstash *s = kstash_open(path, strlen(path), (KstashOptions){0}, &status);
    uint32_t len;
    if (!s || kstash_get_many(s, key, 32, out, KSTASH_MAX_VALUE, &len, 1) != 1 || len == KSTASH_MISS) {
        len = derive(inputs, out);
        if (s) (void)kstash_put_many(s, key, 32, out, len, &len, 1);
    }
    kstash_close(s);  // NULL is OK
    return len;
}
```

In a build, open once and batch the keys:

- `kstash_open` creates missing directories. Pass a nonempty path without NUL bytes. Zero options select a
  256 MiB budget, 1 s writer timeout and no flags. Use one thread at a time per handle. After `fork`, open a new
  handle in the child. Only `kstash_close` accepts a NULL handle. Always pass a status pointer to `kstash_open`
  and an output pointer to `kstash_stats`; a buffer may be NULL only if its length is zero. Passing NULL where
  forbidden aborts the process.
- `kstash_get_many` takes concatenated keys and returns the **number answered**, including misses, or a negative
  argument error. For that prefix only, `lens[i]` is `KSTASH_MISS` or the byte length (zero is a hit). Hits are
  packed in key order in `out`; ignore bytes past their sum. Retry the unanswered suffix with a fresh buffer.
  `KSTASH_MAX_VALUE` bytes guarantee progress. Keep the buffers separate.
- `kstash_put_many` takes concatenated keys, packed values and one `uint32_t` length per key. Buffer sizes are
  bytes except for the length array, whose size is in elements. `KSTASH_OK` does not mean every item was stored.
  `kstash_stats` gives per-handle counters, including hits, writes, oversized values and dropped inserts.
  [API details and status codes](DESIGN.md#14-c-api).

## Guarantees and limits

- A get returns **exactly the bytes put for that key or a miss**. Readers take no lock. The index only suggests
  where to look: a hit requires the full key, length and two checksums over the key and value to verify. The
  library copies bytes into your buffer, never returning pointers into mapped files.
- Values are 0–1,048,575 bytes. Puts are best effort. A busy writer, full disk, bounded search, eviction, stale
  reader, killed process or power failure can mean a miss. There is no per-put durability guarantee. Power loss
  can discard unsynced writes, potentially the whole cache. `KSTASH_SYNC_SEAL` syncs segments when sealed,
  not every publish.
- The budget (1 MiB–64 GiB) applies per format version. After a segment roll, live segments, index and manifest
  fit the budget plus one record. Index growth, rebuilds and budget cuts can temporarily exceed it. Orphans
  awaiting cleanup and unlinked files pinned by readers can still occupy disk. [Space accounting](DESIGN.md#9-invariants).
- kstash never shrinks mapped files. External truncation or a media error on a mapped page can still raise
  `SIGBUS` in the host. See the [contract](DESIGN.md#1-contract).

## Directory maintenance

Pass the store root, not its `v1/` subdirectory. Use a path without symlinks. Different formats coexist with
separate budgets.

```sh
kova-out/release/kstash list ./cache
kova-out/release/kstash remove ./cache v2   # only if v2 is retired
```

`list` reports segment and index counts, apparent bytes in recognized files and the number of foreign entries.
It does not create a store or lock out writes, so counts can change during a scan.

**Stop all users of the retired version first.** `remove` takes its writer lock without waiting. That excludes
an active writer, not readers, queued writers or future opens. It refuses this build's current version, links
and foreign entries. It checks file names and types, not contents: use only a dedicated cache directory and
don't rename directories during removal.

## Measurements and tests

The [Linux x86-64 benchmarks](bench/README.md#results) compare kstash with SQLite, LMDB and libmdbx on
fresh-process lookup and publish times, whole edit-build store cost, bytes written and disk usage. The harness
uses a warm page cache and excludes compilation. The [write-up](docs/writeup.md) explains the design and
failure tests.

```sh
# After the build above
tools/kova test
tools/kova test --release
bench/smoke.sh            # static and shared C libraries
examples/test.sh          # C and Zig 0.17, including cross-language reads
tests/tool.py             # Python 3
tests/real_os.py          # crash, corruption, race and fill suites
```

[Apache-2.0](LICENSE)
