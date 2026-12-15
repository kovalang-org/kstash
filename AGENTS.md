<!-- ape -->
Private docs + task board: if `ape/` exists, run `ape`, then read `ape/_FRAMEWORK.md` and `ape/PROJECT.md`; they
add to this file, which holds the rules shared with everyone working on the code.
<!-- /ape -->

# kstash

An embedded key-value store for derived-data caches (compiler outputs, shaders, bytecode) shared by many short-lived processes on one machine, with no daemon. Written in [Kova](https://github.com/kovalang-org/kova); used as a Kova package or a C library. `DESIGN.md` (format, invariants, API, layout, tests) wins over this file.

## Build and test

From the repository root, always through `tools/kova` (it refuses any Kova but the commit in `kova-commit`):

- `tools/kova check`, `tools/kova test`, `tools/kova test --release`.
- `tools/kova build --release` writes `libkstash.a`, `.so` and `kstash.h` to `kova-out/release/`.
- Kova is new: learn it from `tools/kova doc` (start there), `tools/kova doc <topic>`, `tools/kova doc --search <words>` and the compiler's errors. Quote arguments containing `->` or `<`.

## Rules

- Bytes read from disk are untrusted, and the core never panics on them: a panic aborts the host process, often a compiler. Check lengths, offsets and generations before use, wrap (`+%`) or check arithmetic on them, and treat anything that doesn't verify as a miss.
- Real I/O lives only in `fsdisk` (`std::fs`) and `osdisk` (`fsdisk` plus `mmap` reads through `c.h`), which hold no logic. Everything else uses the disk interface, so the simulated tests (`testing::World`) cover it. C only for OS calls std lacks and CPU intrinsics; no vendored C libraries.
- The API is batch-first and copies values into caller buffers; it never returns views of a mapping. A mapped file is never truncated, and a mapping is unmapped only between calls, after its file left the handle's view.
- Tests state their oracle: after any sequence of puts, kills and damage, a `get` returns exactly the bytes put for that key, or a miss.
- A change to the format or an invariant updates `DESIGN.md` in the same commit.
- Commits: Conventional Commits (`feat(index): …`), the why in the body. Markdown prose isn't hard-wrapped.
