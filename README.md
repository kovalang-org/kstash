# kstash — **K**ill-**S**afe **T**hrowaway **A**rtifact **S**tore, **H**ash-keyed

A crash-safe, daemonless cache for build artifacts shared by many processes: a lost or damaged entry reads as a miss, never as wrong data. Plain C ABI.

## Why kstash?

For compiler outputs, shaders and bytecode, a miss costs time but a wrong hit can silently break a build. With kstash, short-lived processes on one machine share a directory and a disk budget. **Lookups take no locks. Eviction is automatic.** For edits to 1–3 function bodies in our benchmark, kstash wrote a median of 1.0 KiB per build with one process and 1.4 KiB with twelve.

- **One file per entry** is simple, but each entry needs an inode. You manage atomic publication and eviction across processes.
- **SQLite** logs whole pages in WAL mode, even for small changes. Opening the database and preparing statements took longer here than opening kstash.
- **LMDB** lets you set a map size, but you handle eviction. Deletes free space for reuse without shrinking the file.
- **A daemon** is another service to run.

## Build-cache performance

| Measurement | kstash | SQLite (4 KiB pages) | LMDB |
|---|---:|---:|---:|
| 5,000 lookups, 5,000-entry store | 1.65 ms | 4.19 ms | 2.09 ms |
| 5,000 lookups, full store, scattered | 5.35 ms | 18.5 ms | 10.8 ms |
| Total cache time per edit, 1 process | 2.02 ms | 4.98 ms | 2.27 ms |
| Total cache time per edit, 12 concurrent processes | 2.70 ms | 8.31 ms | 3.34 ms |
| Written per edit, 1 process | 1.0 KiB | 24.1 KiB | 52.1 KiB |
| Written per edit, 12 concurrent processes | 1.4 KiB | 32.2 KiB | 60.1 KiB |
| Disk allocated after fill, 256 MiB budget | 246 MiB | 318 MiB | 550 MiB |

[Run 1](bench/README.md#results): AMD Ryzen 5 8600G, Fedora Linux 43, btrfs on NVMe. Fresh processes, warm page cache. Times and write volumes are per-build medians. Writes count bytes passed to write syscalls, not physical disk I/O. Edit totals include open, lookups, publish and close, not compilation.

The [benchmark](bench/README.md#backends) adds LRU eviction to SQLite and LMDB. The three stores differ in what they guarantee after power loss.

## Use it from any language

Use the [Zig binding](examples/zig/kstash.zig) or call the [C API](DESIGN.md#14-c-api) from C++, Rust, Go (cgo), Swift, Odin, Nim or Python (ctypes/cffi). Five functions, plain structs, integers and byte buffers. No callbacks.

| Function | What it does |
|---|---|
| `kstash_open` | Open a directory, creating it if needed. |
| `kstash_get_many` | Copy hits into your buffer. Report lengths or `KSTASH_MISS`. |
| `kstash_put_many` | Store a batch of values, skipping keys already present. |
| `kstash_stats` | Read counters for this handle. |
| `kstash_close` | Release the handle. `NULL` is OK. |

Open once per build and [batch the keys](examples/c/main.c). For a single key, fall back to your own `derive` function on a miss or error:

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

## Install

### Prebuilt libraries

<!-- TODO(release): assets not published yet -->

Check [GitHub Releases](https://github.com/kovalang-org/kstash/releases) for `kstash-<version>-<platform>.tar.gz` (`linux-x86_64`, `linux-arm64` or `macos-arm64`). Prebuilt libraries need no Kova installation. If no archive is available, [build from source](#build-from-source).

Unpack `kstash.h`, `libkstash.a`, the shared library (`libkstash.so` or `libkstash.dylib`) and the `kstash` CLI alongside `main.c`, then link:

```sh
cc -std=c11 -I. main.c libkstash.a -lm -o app
```

### Build from source

kstash is written in [Kova](https://github.com/kovalang-org/kova). Build natively with Kova at commit `ce9c5c617` and a C compiler (Apple's command-line tools on macOS). Set `KOVA` to the Kova executable or link `.kova` to its installation directory. From the repository root:

```sh
tools/kova build --release
k=kova-out/release
cc -std=c11 -O2 -I"$k" cmd/kstash.c -o "$k/kstash"
cc -std=c11 -I"$k" examples/c/main.c "$k/libkstash.a" -lm -o "$k/example"
"$k/example" ./cache    # cold
"$k/example" ./cache    # warm
```

[Verified platforms](DESIGN.md#platform-verification): Linux x86-64 and arm64 (glibc 2.34 or later), macOS arm64.

## Guarantees and limits

- After a process kill, power loss or bit rot, a lookup returns **exactly the bytes put for that key or a miss**.
- Hash all inputs, including dependencies, flags, target and tool version, into a 32-byte key. Each key must always name the same bytes.
- Immutable values must be smaller than 1 MiB. Empty values are valid. Puts are best effort. Power loss can erase the whole cache.
- Set a budget of 1 MiB to 64 GiB per format version (default 256 MiB). Disk usage can [temporarily exceed it](DESIGN.md#9-invariants).
- Use a trusted local directory. Never cache the only copy of your data. [Checksums](DESIGN.md#8-checksum) detect accidental damage, not forgery.
- External truncation or a media error on a mapped page can raise `SIGBUS` in your process. See the [full contract](DESIGN.md#1-contract).

## How it works

Writers append records to segment files. A memory-mapped, open-addressed hash index suggests where to look. Every hit requires a matching key, length and two checksums over the key and value. Starting a new segment evicts the oldest segments as needed to stay within budget.

[Design](DESIGN.md) · [Why it works](docs/writeup.md) · [Benchmarks](bench/README.md)

The [CLI](DESIGN.md#2-files) lists format versions and disk usage with `kstash list PATH`. Stop **all** users of a retired version before running `kstash remove PATH VERSION`.

## Testing

[Simulation](docs/writeup.md#simulation) covered one million seeds. Kill, corruption, race and fill tests passed on Linux x86-64, Linux arm64 and macOS arm64. [Power-loss replay on ext4](docs/writeup.md#real-disk-power-loss-replay) checked 192 crash states with no wrong reads, crashes or failures. [Test commands](DESIGN.md#running-the-tests)

## License

[Apache-2.0](LICENSE)
