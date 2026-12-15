# kstash - Kill-Safe Throwaway Artifact Store, Hash-keyed

**An embedded Kova and C library for caching build artifacts on disk, safe to share between many processes on one machine.**

> [!IMPORTANT]
> kstash is pre-v1, and prebuilt libraries aren't published yet, so you'll need to [build from source](#quick-start). Currently, only Linux (`x86-64`, `arm64`) and macOS (Apple silicon) are supported. See [Status](#status).

kstash is built for compiler outputs, shaders, bytecode and other derived data that can always be rebuilt:

1. **Never wrong**: every hit is checked against its key, length and two checksums. After a process kill, power loss or bit rot, you get exactly the bytes that were put for that key, or a miss.
2. **Cheap for short-lived processes**: opening a store takes ~0.1 ms, lookups take no locks, and a typical edit build writes about 1 KiB.
3. **Bounded disk without a daemon**: set a budget, and kstash evicts old entries by itself as it writes.
4. **Callable from any language**: an idiomatic Kova API and, for any other language, five C functions over plain structs and byte buffers, with no callbacks.

With 12 build processes sharing one cache, kstash's cache work per edit was ~3× faster than SQLite and ~1.2× faster than LMDB, while writing 23–43× fewer bytes. See [Benchmarks](#benchmarks).

## Quick Start

kstash is written in [Kova](https://github.com/kovalang-org/kova). You'll need Kova at commit `ce9c5c617` and a C compiler (Apple's command-line tools on macOS). Set `KOVA` to the Kova executable or link `.kova` to its installation directory, then from the repository root:

```sh
# Build libkstash.a, the shared library and kstash.h into kova-out/release/:
tools/kova build --release

# Build the CLI and the C example:
k=kova-out/release
cc -std=c11 -O2 -I"$k" cmd/kstash.c -o "$k/kstash"
cc -std=c11 -I"$k" examples/c/main.c "$k/libkstash.a" -lm -o "$k/example"

# Run the example twice: the first run fills the cache, the second hits it:
"$k/example" ./cache
"$k/example" ./cache
```

To use kstash in your own project, copy `kstash.h` and `libkstash.a` next to your code and link with `-lm` (or link `libkstash.so`/`libkstash.dylib` instead):

```sh
cc -std=c11 -I. main.c libkstash.a -lm -o app
```

<!-- TODO(release): assets not published yet -->

Once releases are published, [GitHub Releases](https://github.com/kovalang-org/kstash/releases) will have `kstash-<version>-<platform>.tar.gz` archives for `linux-x86_64`, `linux-arm64` and `macos-arm64`, with the header, both libraries and the CLI. These won't need Kova at all.

### Use from Kova

A Kova package depends on kstash directly, with no C in between. Tags aren't published yet, so for now add a checkout as a path dependency, from your package:

```sh
kova add ../kstash   # writes kstash = { path = "../kstash" } under [deps]
```

Then `import kstash` gives the [Kova API](DESIGN.md#13-kova-api): `kstash::Store` with `open`, `get_many`, `put_many`, `stats` and `close`, the same calls as the C API. For a single key, fall back to your own `derive` on a miss or an error:

```kova
import kstash
import std

// Your code: the value for `inputs`, at most kstash::MAX_VALUE bytes.
fn derive(inputs: []u8) List<u8> {
    return inputs.clone()
}

pub fn cached(path: String, key: [32]u8, inputs: []u8, io: std::Io) List<u8> {
    var s: kstash::Store!kstash::OpenError = kstash::Store.open(path, kstash::Options{ .. }, io)
    if s.error != null {
        return derive(inputs)  // a failed open needn't fail the build
    }
    var out = List<u8>.filled(usize(kstash::MAX_VALUE), 0)
    var lens: [1]u32 = [kstash::MISS]
    let n: usize!kstash::ArgumentError = s->get_many(key, mut out, mut lens, io)
    if n.error == null && n == 1 && lens[0] != kstash::MISS {
        out->keep_first(usize(lens[0]))
    } else {
        out = derive(inputs)
        if s->put_many(key, out, [u32(out.len())], io).error != null {}
    }
    (own s).close(io)
    return out
}
```

For batches, see the [Kova example](examples/kova/src/main.kova).

## The Problem

Build tools cache derived data under a hash of its inputs. With parallel builds, multiple worktrees or a swarm of agents, many short-lived processes on one machine want to share that cache. For this kind of data, a miss only costs time, but a wrong hit can silently break a build.

The usual options all leave work for you:

1. **One file per entry**: simple, but every entry costs an inode, and you have to handle atomic publication and eviction across processes yourself.
2. **SQLite**: WAL mode logs whole pages even for small changes, and every process pays to open the database and prepare its statements (~4× kstash's open time in our benchmark).
3. **LMDB**: you set a map size, but eviction is up to you, and deleting entries frees space for reuse without ever shrinking the file.
4. **A daemon**: yet another service to install, run and keep alive.

## How It Works

kstash does one narrow job: 32-byte hash keys, immutable values, and no deletes, overwrites or transactions. Each feature left out removes a class of states to get right after a crash.

- **Append-only segments**: writers append records to segment files, one writer at a time. kstash never shrinks a file that may be memory-mapped, so its own writes can't crash a reader in another process.
- **Lock-free, verified lookups**: a memory-mapped hash index only suggests where to look. A hit needs a matching key and length, plus two checksums over the key and value; anything else is a miss.
- **Built-in eviction**: starting a new segment evicts the oldest ones to stay within budget. Entries that are hit when they're close to eviction get copied forward, so the working set survives.
- **Cooperative publishing**: while waiting for the writer lock, a process rechecks the store and drops entries another process has already published, so concurrent builds of the same code don't write everything twice.
- **Copies, not pointers**: values are copied into your buffers, so no pointer into a mapping ever leaves the library.

For the on-disk format, invariants and protocols, see [DESIGN.md](DESIGN.md). For why the design works, see [docs/writeup.md](docs/writeup.md).

## Usage

### C API

Use the [Zig binding](examples/zig/kstash.zig), or call the [C API](DESIGN.md#14-c-api) directly from C, C++, Rust, Go (cgo), Swift, Odin, Nim or Python (ctypes/cffi):

| Function | Description |
| --- | --- |
| `kstash_open` | Open a cache directory, creating it if needed |
| `kstash_get_many` | Copy hits into your buffer, and report each value's length or `KSTASH_MISS` |
| `kstash_put_many` | Store a batch of values, skipping keys already present |
| `kstash_stats` | Read counters for this handle |
| `kstash_close` | Release the handle (`NULL` is OK) |

Open the store once per build and [batch your keys](examples/c/main.c) into as few calls as possible. For a single key, fall back to your own `derive` function on a miss or an error:

```c
#include "kstash.h"
#include <string.h>

// Your code: write at most KSTASH_MAX_VALUE bytes and return the length.
uint32_t derive(const void *inputs, uint8_t *out);

uint32_t cached(const char *path, const uint8_t key[32], const void *inputs,
                uint8_t out[KSTASH_MAX_VALUE]) {
    int32_t status;
    Kstash *s = kstash_open(path, strlen(path), (KstashOptions){0}, &status);
    uint32_t len;
    int64_t n = s ? kstash_get_many(s, key, 32, out, KSTASH_MAX_VALUE, &len, 1) : 0;
    if (n != 1 || len == KSTASH_MISS) {
        len = derive(inputs, out);
        if (s) (void)kstash_put_many(s, key, 32, out, len, &len, 1);
    }
    kstash_close(s);
    return len;
}
```

### CLI

Each on-disk format version lives in its own subdirectory (`v1/`, then `v2/` beside it), so old and new library versions can share a cache path without wiping each other. The `kstash` CLI manages these versions:

```sh
# List format versions and their disk usage:
kstash list ./cache

# Remove a retired format version (stop ALL of its users first):
kstash remove ./cache v2
```

## Guarantees and Limits

- **Reads**: after a process kill, power loss or bit rot, a lookup returns exactly the bytes put for that key, or a miss.
- **Keys**: 32-byte hashes of all inputs, including dependencies, flags, target and tool version. A key must always name the same bytes; the first value put for a key wins.
- **Values**: immutable and smaller than 1 MiB. Empty values are fine.
- **Writes**: puts are best effort, and power loss can erase the whole cache. Never cache the only copy of your data.
- **Budget**: 1 MiB to 64 GiB per format version (256 MiB by default). Disk usage can [temporarily exceed it](DESIGN.md#9-invariants).
- **Trust**: use a trusted local directory. [Checksums](DESIGN.md#8-checksum) catch accidental damage, not forgery.
- **`SIGBUS`**: something other than kstash truncating its files, or a media error on a mapped page, can raise `SIGBUS` in your process.

See the [full contract](DESIGN.md#1-contract) for details.

## Benchmarks

### Build Cache

Each build is a fresh process that opens the store, looks up 5,000 keys (one per function body of a real Kova program, median value 423 B), publishes its misses in one batch, and closes. Edit builds change 1–3 function bodies, with 1 or 12 worktrees building at once against one store with a 256 MiB budget.

Median per build, lower is better:

| | kstash | SQLite | LMDB |
| --- | --- | --- | --- |
| 5,000 lookups, small store | **1.65 ms**<br>(1×) | 4.19 ms<br>(2.54×) | 2.09 ms<br>(1.27×) |
| 5,000 lookups, full store | **5.35 ms**<br>(1×) | 18.5 ms<br>(3.46×) | 10.8 ms<br>(2.02×) |
| Cache time per edit, 1 process | **2.02 ms**<br>(1×) | 4.98 ms<br>(2.47×) | 2.27 ms<br>(1.12×) |
| Cache time per edit, 12 processes | **2.70 ms**<br>(1×) | 8.31 ms<br>(3.08×) | 3.34 ms<br>(1.24×) |
| Written per edit, 1 process | **1.0 KiB**<br>(1×) | 24.1 KiB<br>(24×) | 52.1 KiB<br>(52×) |
| Written per edit, 12 processes | **1.4 KiB**<br>(1×) | 32.2 KiB<br>(23×) | 60.1 KiB<br>(43×) |
| Disk after writing 4.7× the budget | **246 MiB**<br>(1×) | 318 MiB<br>(1.29×) | 550 MiB<br>(2.24×) |

_Note 1_: neither SQLite nor LMDB bounds its own size, so the benchmark adds what you'd have to write yourself: a byte counter and LRU eviction down to 95% of the budget. None of the three syncs on every publish.

_Note 2_: the stores promise different things after power loss. kstash can lose entries, which then read as misses. SQLite (4 KiB pages, `synchronous=NORMAL`) can lose recent commits but stays consistent. LMDB (`MDB_NOSYNC`) can lose recent commits or corrupt the database.

_Note 3_: "cache time" covers open, lookups, publish and close, not compilation. "Written" counts bytes passed to write syscalls, not physical disk I/O. The full store's 5,000 entries are scattered among other entries.

_Note 4_: run 1 of 2 on an AMD Ryzen 5 8600G, Fedora 43, btrfs on NVMe, with a warm page cache. See [bench/README.md](bench/README.md#results) for both runs, libmdbx, SQLite with 16 KiB pages, every backend's configuration and reproduction steps.

## Status

- **Pre-v1**: the Kova and C APIs may still change before v1.
- **Platforms**: Linux (`x86-64`, `arm64`, glibc 2.34 or later) and macOS (Apple silicon). See [platform verification](DESIGN.md#platform-verification).
- **Testing**: [simulation](docs/writeup.md#simulation) covered one million seeds. Kill, corruption, race and fill tests passed on all three platforms, and [power-loss replay on ext4](docs/writeup.md#real-disk-power-loss-replay) checked 192 crash states with no wrong reads, crashes or failures. See [test commands](DESIGN.md#running-the-tests).
- **No prebuilt libraries yet**: build from source until the first release.

## Docs

- [DESIGN.md](DESIGN.md): the contract, on-disk format, invariants, full Kova and C APIs and test commands.
- [docs/writeup.md](docs/writeup.md): what a build cache needs from a store, and why kstash's design delivers it.
- [bench/README.md](bench/README.md): the benchmark workload, every backend's configuration, full results and how to reproduce them.
- [examples/](examples/): C, Kova and Zig examples.

## License

Licensed under [Apache-2.0](LICENSE).
