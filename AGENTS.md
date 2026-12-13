<!-- ape -->
Private docs + task board: if `ape/` exists, run `ape`, then read `ape/_FRAMEWORK.md` and `ape/PROJECT.md`; they
add to this file, which holds the rules shared with everyone working on the code.
<!-- /ape -->

# kstash

An embedded key-value store for derived-data caches (compiler outputs, shaders, bytecode) shared by many short-lived processes on one machine, with no daemon. Written in [Kova](https://github.com/kovalang-org/kova); ships as a C library. Keys are hashes, values are immutable, a size budget bounds the disk, and damage after a crash reads as a miss, never as wrong data. Design: `DESIGN.md` (format, invariants, API, tests); it wins over this summary.

## Learning Kova

Kova is new; you have not seen it before. Learn it only from:
- `tools/kova --help`, `tools/kova doc` (start there), `tools/kova doc <topic>`, `tools/kova doc --search <words>`, `tools/kova doc --src <name>` for a std function's source;
- the compiler's errors and their fixes (`tools/kova check`, `--apply=<code>`);
- this repository's own code.

Do not read Kova's compiler repository, its design documents, or any other Kova program on this machine, and do not search the web for Kova. When the docs and errors are not enough, that is a finding (below), not something to work around by reading elsewhere. Quote `kova doc` arguments that contain `->` or `<`: unquoted, the shell treats them as redirections (`tools/kova doc 'fs::RandomAccessFile->write_at'`).

## Build and test

- `tools/kova check`, `tools/kova test`, `tools/kova test --release`, `tools/kova build --release` (writes `kova-out/release/libkstash.a`, `.so`, `kstash.h`), from the repository root.
- Layout, modules and test files: `DESIGN.md`.
- Commits: Conventional Commits (`feat(index): …`, `test(sim): …`, `fix: …`), the why in the body.

## Rules

- Markdown prose isn't hard-wrapped: one line per paragraph or list item.
- Bytes read from disk are untrusted. The core never panics on them: lengths, offsets and generations are checked before use, arithmetic on them wraps (`+%`) or is checked, and anything that doesn't verify is a miss. A panic aborts the host process (a C caller can't catch it), and the host is often a compiler.
- Real I/O lives only in the disk modules: `fsdisk` (`std::fs`) and `osdisk` (`fsdisk` plus `mmap` reads through `c.h`). They hold no logic. Everything else uses the disk interface, so the simulated tests (`testing::World`) cover it. C is for OS calls std lacks and CPU intrinsics only; no vendored C libraries.
- The C API is batch-first and copies values into caller buffers. It never returns pointers into a mapping.
- A mapped file is never truncated. No view of a mapping leaves the disk module; a mapping is unmapped only between calls, after its file left the handle's view.
- Every change to the format or to an invariant updates `DESIGN.md` in the same commit.
- Tests state their oracle: after any sequence of puts, kills and damage, a `get` returns exactly the bytes that were put for that key, or a miss.

## Kova findings

When Kova itself gets in your way, record it as a finding: a compiler crash or abort; an internal error or a "not supported yet" message (exit status 125); a suggested fix that is wrong or doesn't compile; an error that didn't tell you what to do; a doc you looked for and didn't find (what you searched for); a std function you reached for and that is missing or slow; anything that took more than a few tries; and anything that felt wrong, tedious or surprising even though it worked. Then go on: write it another way if you can, else move to the next piece. Don't edit Kova or its std.
