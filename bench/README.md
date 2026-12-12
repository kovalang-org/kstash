# bench

The Kova build-cache workload against kstash, SQLite, LMDB and libmdbx: the bench behind the gate in `DESIGN.md`
§16.6. A compiler caches each function body's compiled output under a hash of its inputs; every build is a fresh
process that looks up all its bodies, compiles the misses and publishes them, while other worktrees' builds do
the same on the same store.

## Run

```sh
bench/build.sh          # fetches LMDB 0.9.36 (git tag, commit pinned) + libmdbx 0.14.4 (sha256 pinned), builds bench/build/bench
bench/gate.py           # sqlite sqlite16k lmdb mdbx: ~11 min, prints the table below; raw rows in bench/results/
bench/gate.py kstash sqlite sqlite16k lmdb mdbx    # + the verdict (Win rule)
```

Needs Linux (`/proc`, `du`, `findmnt`), `zig` 0.17, system `libsqlite3`, `git`, `curl`, `tar` with xz,
`sha256sum`, `python3`; `strace` for the syscall row (required for a passing verdict).
The kstash backend links `kova-out/release/libkstash.a` and translates its `kstash.h` (`tools/kova build
--release` first, then `build.sh`; `KSTASH_OUT=<dir>` points elsewhere); without them a stub stands in and the
backend refuses to open. `gate.py --runs --reps --colds --edits --fillx --mib` shrink a run for a quick check.

The host is shared: `gate.py` runs under `nice 10`, starts at most 12 store processes at once, keeps stores in
`/var/tmp/kstash-bench.*` and deletes each after its step, and all of them on failure, Ctrl-C or `SIGTERM`. A
build or fill process that fails or crashes is reported with its exit status or signal, counted in the
"crashed or failed processes" row, and makes `gate.py` exit non-zero. A failed verdict also exits non-zero.

`bench/build/bench build|fill key=value…` runs one process by hand; the keys are `Opts` in `bench.zig`.
`python3 bench/test_gate.py` tests the comparisons without running the benchmark.

## Workload

- **Keys**: 32 bytes, Blake3 of the body's module's dependency state and the body's text.
- **Values**: 1.3 × the code size of a body of a real Kova program + 100 B, clamped to 200 B–16 KiB: median 423 B,
  mean 1,029 B, max 12 KiB (`code-sizes.txt`). A value is a pure function of its key, so every hit is checked:
  exactly the bytes put, or it counts as a wrong read.
- **A build**: 5,000 bodies in 250 modules. One process: open the store, look up all 5,000 keys, check the hits,
  compute the misses (untimed), publish them in one batch, close. Values come back through a 1 MiB buffer, as
  kstash's `get_many` hands them out: a backend answers keys until the next value doesn't fit, the caller
  consumes the buffer (the check, untimed) and asks for the rest.
- **Worktrees**: K = 1, 4, 12 at once on one store; each runs a cold build, then 20 edit builds (1–3 bodies
  change each). About 10% of modules are private to a worktree (their dependency state differs). Each cold
  build publishes 5,000 entries if it reads an empty store, about 500 if another worktree has published first.
- **Stores** (budget 256 MiB): *small*: one cold build's 5,000 entries. *Full, scattered*: 4 fillers write 0.8
  budget of entries with the build's 5,000 spread evenly among them, then all-hit builds. *Fill*: 4 fillers
  write 4.7 budgets in batches of 500 (evicting from about the first budget on), then a cold build and all-hit
  builds of its entries, published together.

## Backends

| | store | configuration |
|---|---|---|
| `kstash` | this repository, C API (`DESIGN.md` §14) | defaults; budget = `mib` |
| `sqlite` | system libsqlite3, one WAL database: `e(key PRIMARY KEY, value, used)` + index on `used`, `meta` (the byte counter) | 4 KiB pages, `synchronous=NORMAL`, `mmap_size` 4 × budget, busy handler sleeps 200 µs, no automatic checkpoint at close, WAL truncation past 1 MiB (below) |
| `sqlite16k` | the same, 16 KiB pages | the same |
| `lmdb` | LMDB 0.9.36, tables `e`, `lru`, `meta` | `MDB_NOSYNC`, readahead on, map 64 GiB |
| `mdbx` | libmdbx 0.14.4, same tables | `MDBX_SAFE_NOSYNC`, readahead on, close without sync; grows by 16 MiB, shrinks when 64 MiB are free |

Neither SQLite nor LMDB/libmdbx bound their size or evict, so the bench adds what a user would: a byte counter
(value + 40 B per entry), eviction of the least recently used down to 95% of the budget when a publish passes
it, and a hit's last-used time rewritten when it is over an hour old. Each runs in the configuration that was
fastest on this workload (`gate.py` `CONFIG`); none of them syncs per publish, as kstash doesn't.

SQLite's WAL: by default the last connection to close checkpoints and deletes the WAL (3 `fdatasync`s, ~2.5 ms
per build: with one build at a time, every build is the last out). Turning that off alone is worse: the next
first opener rebuilds the WAL index from the WAL, forgets what was already checkpointed, and every commit's
autocheckpoint copies the whole WAL again (measured: 8.8 ms and 6.4 MiB written per edit build). So the bench
turns off the last-close checkpoint (`SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE`), keeps autocheckpoint, and checks the
WAL size after a write commit and at close. Over 1 MiB it tries `wal_checkpoint(TRUNCATE)` without the busy
handler. It can copy pages and sync, but doesn't wait for readers or writers: a later commit or close retries.
This is a threshold, not a hard bound. The process doing the work pays the time (publish or close) and writes,
even for pages from earlier builds. Edit build, store total, K = 1: 7.5 → 4.5 ms; K = 12 unchanged. The counter
row is created once, not inserted (ignored) at every open, which took the writer lock (open p95 at K = 12:
3.0 → 0.4 ms).

Durability after power loss or OS crash:

- `kstash`: syncs new indexes, and the manifest and directory at each roll (about every 8 MiB written,
  `DESIGN.md` §11), not segment data (unless `KSTASH_SYNC_SEAL`): recent entries may be misses.
- `sqlite`, `sqlite16k`: `synchronous=NORMAL`: most commits don't sync. Checkpoints sync the WAL and database;
  reusing the WAL can sync its header. Recent commits may be lost; the database stays consistent.
- `lmdb`: `MDB_NOSYNC` without `MDB_WRITEMAP` never syncs: a system crash may lose recent commits or corrupt the
  database. Weaker than kstash, so its write numbers are a conservative bar.
- `mdbx`: `MDBX_SAFE_NOSYNC` can still sync under space pressure. A system crash rolls back to the last synced
  commit. No explicit threshold: `MDBX_opt_sync_bytes` (`syncbytes=8388608`) didn't give one sync per 8 MiB
  here. On reopening an unsynced store with no other openers, libmdbx reinitializes the lock file and counts the
  whole used database as unsynced. At K = 1, edits 2–10 all synced the data file (edit publish 0.09 → 1.4 ms).
  A 64 MiB-budget fill ended at 144 MiB with or without it.

## Rows

All times are per build process, warm page cache (no cold-cache row). Each cell is "run 1 · run 2": `gate.py`
runs the whole matrix twice, the backends in reverse order the second time. Within a run: "median (min)" over 15
all-hit builds, "median / p95" over all builds of the step.

- **lookups**: looking up the build's 5,000 keys and copying the values out, open excluded.
- **open**: opening the store in a fresh process. SQLite's open includes `CREATE … IF NOT EXISTS` (which loads
  the schema), the counter-row check and preparing its statements.
- **misses in all-hit builds**: should be 0; more means the store lost entries it had room for.
- **cold publish**: publishing a worktree's first build's misses, lock waits included. K = 1: 5 fresh stores,
  one cold build each.
- **edit lookups / publish**: the 20 × K edit builds (K = 1: 100, over the 5 stores).
- **edit build, store total**: open + lookups + publish + close of an edit build: what the store adds to it.
- **written per edit build**: bytes passed to write syscalls (`wchar` of the process, before open to after close).
  Writes through a writable shared mapping wouldn't show, so each build fails if, after its publish, it holds
  one of anything but a lock or shared-memory file (`-shm`, `.lck`, `lock.mdb`, `.lock`).
- **lock waits**: waits for the writer lock and their total, over all builds of K = 12 (SQLite's busy handler
  polls: count = sleeps; the others block: count = waits > 50 µs).
- **syscalls per edit build**: `strace -f -c` of one extra K = 1 edit (libc start and exit included); excluded
  from timing samples.
- **disk after the fill**: `du` of the store after writing 4.7 budgets (the budget is 256 MiB).
- **publish per entry**: median of time / entries over each filler's 10,000-entry windows (last may be shorter)
  ending within its first or last share of a budget. Each filler's last batch includes its close, so a retried
  checkpoint counts. **Longest fill batch** is the maximum across all four fillers.
- **wrong reads**: hits whose bytes differ from what was put, over every build. Must be 0.
- **errors**: failed calls (lock timeouts included).
- **crashed or failed processes**: non-zero exits, signals, incomplete fills and worker exceptions. Must be 0.

## Win rule

`gate.py` prints the bench verdict when `kstash` is among the backends (`--candidate` names another). For the
gate (`DESIGN.md` §16.6), use the defaults and run all backends in one session. In **each** run:

- Lower is better. Beat both SQLite configurations strictly on all timing, written, syscall, disk and fill rows;
  also beat LMDB on lookups, including edit lookups. Compare unrounded medians where shown, the single value
  otherwise (including the longest fill batch). Min, p95 and lock waits are diagnostic; no speed bar for libmdbx.
- Both apparent and allocated disk ≤ 1.1 × budget for kstash. Every kstash edit, including the traced one, must
  write ≤ 4 KiB. This includes the values themselves: some edits exceed 4 KiB in payload alone.
- No misses in all-hit builds, wrong reads, errors or failed processes. Missing comparisons fail, including a
  missing run, required backend or syscall count. The separate correctness suites must also have zero wrong reads.

Medians vary by 5–12× between sessions on a loaded host (the fill rows most); requiring at least two runs, in
opposite orders, keeps one quiet or noisy stretch from deciding a win.

## Differences from the original build-cache harness

This is a copy of the Kova build-cache workload's harness, cut down to the store comparison:

- `build` runs a fresh process per build like the original's `open` mode, not its long-lived `run` mode.
  Defaults here: 5,000 bodies, 250 modules, 256 MiB. SQLite's `walcap` is in KiB, not MiB.
- Values come back through a 1 MiB caller buffer with `get_many`'s contract, not one reused value buffer or all
  ~5 MB at once (packing everything timed memcpy: LMDB 4.0 vs 1.7 ms); one read transaction per build on
  SQLite, LMDB and libmdbx.
- Every hit is checked against the bytes put (`wrong`), untimed; the fill can scatter a build's entries
  (`scatter=`).
- LMDB runs without `MDB_WRITEMAP`: with it, LMDB writes through a writable shared mapping and the written-bytes
  metric can't see those writes (the bench now fails such a build). Stock LMDB, without the original's
  page-size patch.
- No cold-cache row: warm page cache only.
- Dropped: the original's file-per-entry and pack-file backends, including those tied to the compiler's store,
  its crash, verify, pin and hold modes (kstash's crash and race suites are in its tests), and its stat tools.

## Results

2026-12-12, AMD Ryzen 5 8600G (6 cores, 12 threads), NVMe, `/var/tmp` on btrfs, Fedora 43, SQLite 3.50.2; budget
256 MiB, defaults (2 runs, 15 lookup reps, 5 K = 1 stores, 20 edit builds per worktree); 654 s. Load 4–6 from
other work on the host, 12 during run 1's `mdbx` (its open and K = 1 total show it) and 7–8 during run 2's
`lmdb`. LMDB's last-budget fill rows are 5× an earlier session's (55 µs) in both runs: the variation the two-run
rule is for, which doesn't remove a whole session's.

These baseline samples include the mapping check in close time, exclude filler close from the last batch and
use one read per `/proc/self/io` sample rather than reading through EOF. The gate measures all backends afresh;
it doesn't compare against this table.

| | sqlite | sqlite16k | lmdb | mdbx |
|---|---|---|---|---|
| lookups, 5k-entry store (ms, fresh process, median (min)) | 3.99 (3.91) · 3.90 (3.86) | 3.71 (3.53) · 4.33 (3.85) | 2.27 (2.10) · 2.09 (1.70) | 2.94 (2.48) · 2.68 (2.25) |
| lookups, full store, scattered | 19.5 (18.9) · 18.8 (18.3) | 15.1 (14.3) · 16.0 (15.5) | 9.10 (8.85) · 9.96 (9.73) | 8.24 (7.82) · 11.1 (9.60) |
| lookups, full store, published together | 12.7 (12.3) · 13.4 (13.1) | 9.41 (9.09) · 9.07 (8.94) | 10.5 (9.63) · 10.6 (9.83) | 11.3 (10.4) · 8.02 (7.49) |
| open, 5k-entry store (ms, median (min)) | 0.41 (0.40) · 0.38 (0.37) | 0.41 (0.38) · 0.48 (0.41) | 0.07 (0.06) · 0.07 (0.06) | 9.23 (3.03) · 2.10 (1.42) |
| open, full store, scattered | 0.45 (0.42) · 0.41 (0.40) | 0.43 (0.40) · 0.43 (0.40) | 0.07 (0.06) · 0.07 (0.06) | 3.32 (3.25) · 1.56 (1.49) |
| open, full store, published together | 0.41 (0.40) · 0.44 (0.42) | 0.45 (0.43) · 0.40 (0.38) | 0.08 (0.07) · 0.07 (0.07) | 1.55 (1.35) · 9.60 (4.95) |
| misses in all-hit builds (small / scattered / together) | 0 / 0 / 0 · 0 / 0 / 0 | 0 / 0 / 0 · 0 / 0 / 0 | 0 / 0 / 0 · 0 / 0 / 0 | 0 / 0 / 0 · 0 / 0 / 0 |
| cold publish K = 1 (ms, median / p95) | 43.2 / 80.8 · 44.8 / 47.4 | 22.0 / 22.5 · 23.8 / 28.9 | 8.59 / 11.2 · 8.57 / 8.88 | 9.80 / 12.0 · 9.70 / 10.2 |
| cold publish K = 4 | 30.6 / 35.0 · 36.1 / 39.6 | 28.4 / 33.6 · 21.7 / 28.1 | 16.1 / 24.2 · 15.8 / 22.6 | 14.7 / 35.8 · 14.6 / 25.7 |
| cold publish K = 12 | 55.0 / 88.2 · 56.2 / 81.3 | 41.2 / 71.3 · 58.9 / 84.4 | 43.7 / 71.1 · 34.2 / 58.4 | 98.5 / 186.7 · 62.6 / 119.2 |
| edit lookups K = 1 | 4.36 / 5.17 · 4.20 / 4.85 | 3.88 / 4.53 · 4.45 / 5.14 | 2.28 / 2.73 · 1.62 / 2.12 | 2.70 / 3.24 · 2.32 / 2.95 |
| edit lookups K = 4 | 4.46 / 6.30 · 4.50 / 5.20 | 4.00 / 4.30 · 5.04 / 6.42 | 2.88 / 3.57 · 1.92 / 2.79 | 2.27 / 2.87 · 2.15 / 2.71 |
| edit lookups K = 12 | 6.99 / 13.1 · 7.05 / 10.3 | 6.58 / 8.01 · 7.79 / 16.0 | 3.10 / 8.23 · 2.62 / 5.50 | 3.27 / 7.82 · 2.76 / 5.86 |
| edit publish K = 1 | 0.14 / 0.26 · 0.12 / 0.18 | 0.18 / 1.56 · 0.21 / 3.95 | 0.11 / 0.14 · 0.08 / 0.12 | 0.08 / 0.12 · 0.08 / 0.12 |
| edit publish K = 4 | 1.41 / 2.90 · 1.71 / 2.35 | 1.63 / 2.42 · 1.81 / 4.62 | 0.14 / 0.24 · 0.11 / 0.23 | 0.12 / 10.8 · 0.12 / 0.31 |
| edit publish K = 12 | 0.66 / 7.54 · 0.77 / 6.88 | 0.79 / 6.07 · 0.58 / 8.42 | 0.14 / 0.58 · 0.13 / 1.01 | 0.12 / 36.7 · 0.12 / 22.6 |
| edit build, store total K = 1 (open+lookups+publish+close) | 5.35 / 6.72 · 5.08 / 6.01 | 4.83 / 7.39 · 5.51 / 9.28 | 2.61 / 3.16 · 1.89 / 2.45 | 14.1 / 25.1 · 4.54 / 5.58 |
| edit build, store total K = 4 | 5.98 / 9.36 · 6.40 / 8.14 | 6.00 / 6.87 · 7.11 / 10.8 | 3.31 / 3.99 · 2.26 / 3.17 | 10.0 / 27.6 · 3.24 / 8.02 |
| edit build, store total K = 12 | 8.76 / 18.7 · 8.66 / 17.4 | 8.15 / 14.0 · 10.8 / 22.7 | 3.59 / 10.5 · 3.06 / 7.48 | 6.20 / 43.6 · 3.90 / 26.3 |
| written per edit build K = 1 (KiB, median / max) | 24.1 / 36.2 · 24.1 / 36.2 | 80.1 / 384.1 · 80.1 / 384.1 | 52.1 / 72.1 · 52.1 / 72.1 | 48.2 / 76.2 · 50.2 / 76.2 |
| written per edit build K = 4 | 36.2 / 768.1 · 36.2 / 788.2 | 128.1 / 848.1 · 112.1 / 880.1 | 58.1 / 84.1 · 58.1 / 84.1 | 62.2 / 88.2 · 60.2 / 88.2 |
| written per edit build K = 12 | 32.2 / 916.3 · 32.2 / 928.2 | 96.1 / 1344.1 · 96.1 / 880.1 | 60.1 / 92.1 · 60.1 / 84.1 | 56.2 / 88.2 · 60.2 / 104.4 |
| lock waits K = 12 (count / ms, all builds) | 3117 / 815 · 3118 / 810 | 2561 / 666 · 3397 / 933 | 37 / 751 · 40 / 597 | 54 / 2360 · 55 / 1480 |
| syscalls per edit build (whole process) | 381 · 381 | 265 · 265 | 149 · 149 | 235 · 235 |
| disk after the fill (MiB, apparent) | 314 · 319 | 312 · 313 | 549 · 551 | 544 · 544 |
| disk after the fill (MiB, allocated) | 314 · 319 | 312 · 313 | 549 · 551 | 544 · 544 |
| publish per entry, first budget of the fill (µs) | 117.3 · 87.1 | 130.5 · 132.6 | 33.7 · 41.2 | 255.4 · 301.3 |
| publish per entry, last budget of the fill (µs) | 163.8 · 156.6 | 227.1 · 213.2 | 291.4 · 301.2 | 361.5 · 319.3 |
| longest fill batch (ms) | 686.2 · 1261.8 | 5490.4 · 2907.0 | 1569.3 · 1649.8 | 10205.9 · 2834.0 |
| wrong reads | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 |
| errors | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 |
| crashed or failed processes | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 |

- SQLite's syscalls per edit build include its WAL recovery: the first process to open the store reads the WAL
  frame by frame, one `pread` per page: more with 4 KiB pages than with 16 KiB.
- `sqlite16k` errors on a loaded host: the fill's longest batches pass SQLite's 5 s busy limit (another filler
  evicting or checkpointing) and the put fails; seen once (4 errors) in an earlier session, 0 here.
