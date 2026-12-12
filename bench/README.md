# bench

The Kova build-cache workload against kstash, SQLite, LMDB and libmdbx: the bench behind the gate in `DESIGN.md`
§16.6. A compiler caches each function body's compiled output under a hash of its inputs; every build is a fresh
process that looks up all its bodies, compiles the misses and publishes them, while other worktrees' builds do
the same on the same store.

## Run

```sh
tools/kova build --release
bench/smoke.sh          # C API: link both libraries, write and reopen each other's stores in fresh processes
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
  Median / mean / max, including the extra traced edit at K = 1. Writes through a writable shared mapping
  wouldn't show, so each build fails if, after its publish, it holds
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
- Both apparent and allocated disk ≤ 1.1 × budget for kstash. Mean `wchar` ≤ 4,096 B per edit build for each K
  in each run; max reported. This includes the values themselves: some edits exceed 4 KiB in payload alone.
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

2026-12-13 00:24, AMD Ryzen 5 8600G (6 cores, 12 threads), NVMe, `/var/tmp` on btrfs, Fedora 43, SQLite 3.50.2,
Kova e3cc604db (`--release`). `nice -n 10 bench/gate.py kstash sqlite sqlite16k lmdb mdbx`, defaults, 256 MiB,
517 s. Load before: 2.8; after each backend: 1.8–5.1. Cells: run 1 · run 2 (reverse backend order).

**Gate: fail.** kstash beat both SQLite configurations on every judged row except cold publish. There it lost
to 16 KiB pages at K = 1 and 4 in both runs, to 4 KiB pages at K = 4 in run 2, and to both at K = 12 in run 2.
Against LMDB it won both full-store lookup rows but lost small-store and all three edit lookup rows in both
runs. Mean bytes written per edit: 1,794 / 2,361 / 2,418 B at K = 1 / 4 / 12 in both runs. Both disk sizes
were below budget. No wrong reads, all-hit misses, errors or failed processes in the bench.

| | kstash | sqlite | sqlite16k | lmdb | mdbx |
|---|---|---|---|---|---|
| lookups, 5k-entry store (ms, fresh process, median (min)) | 1.78 (1.67) · 2.05 (1.76) | 3.44 (3.27) · 3.52 (3.23) | 3.20 (2.96) · 3.37 (2.97) | 1.49 (1.37) · 1.40 (1.26) | 1.57 (1.42) · 1.43 (1.26) |
| lookups, full store, scattered | 5.47 (5.13) · 5.25 (4.91) | 17.2 (16.2) · 17.1 (16.7) | 13.8 (13.5) · 13.5 (13.1) | 8.25 (7.68) · 8.26 (7.99) | 7.14 (6.74) · 6.94 (6.49) |
| lookups, full store, published together | 2.11 (2.02) · 2.12 (2.07) | 11.2 (10.9) · 11.1 (10.8) | 6.95 (6.70) · 7.12 (6.64) | 6.86 (6.18) · 7.36 (6.77) | 6.82 (6.12) · 7.19 (6.60) |
| open, 5k-entry store (ms, median (min)) | 0.10 (0.10) · 0.10 (0.10) | 0.34 (0.31) · 0.34 (0.32) | 0.34 (0.32) · 0.36 (0.32) | 0.08 (0.05) · 0.06 (0.05) | 8.18 (5.00) · 1.79 (1.23) |
| open, full store, scattered | 0.11 (0.10) · 0.10 (0.10) | 0.40 (0.38) · 0.40 (0.39) | 0.40 (0.38) · 0.39 (0.37) | 0.06 (0.05) · 0.06 (0.06) | 1.37 (1.27) · 1.34 (1.27) |
| open, full store, published together | 0.10 (0.08) · 0.10 (0.08) | 0.37 (0.35) · 0.39 (0.37) | 0.37 (0.36) · 0.36 (0.33) | 0.06 (0.06) · 0.06 (0.05) | 1.29 (1.16) · 1.30 (1.25) |
| misses in all-hit builds (small / scattered / together) | 0 / 0 / 0 · 0 / 0 / 0 | 0 / 0 / 0 · 0 / 0 / 0 | 0 / 0 / 0 · 0 / 0 / 0 | 0 / 0 / 0 · 0 / 0 / 0 | 0 / 0 / 0 · 0 / 0 / 0 |
| cold publish K = 1 (ms, median / p95) | 21.1 / 21.3 · 30.1 / 32.2 | 32.9 / 38.0 · 33.1 / 33.7 | 21.0 / 24.6 · 21.2 / 28.8 | 7.79 / 8.26 · 7.90 / 9.09 | 8.52 / 8.88 · 8.26 / 8.66 |
| cold publish K = 4 | 26.5 / 33.8 · 63.8 / 70.6 | 30.3 / 34.8 · 30.0 / 34.1 | 18.6 / 24.3 · 28.7 / 34.3 | 12.7 / 18.4 · 12.7 / 20.0 | 13.5 / 36.9 · 14.7 / 25.1 |
| cold publish K = 12 | 43.0 / 64.3 · 56.3 / 92.3 | 53.8 / 83.9 · 51.4 / 74.8 | 47.3 / 78.3 · 48.0 / 80.1 | 30.5 / 53.7 · 30.4 / 54.5 | 80.1 / 150.8 · 54.3 / 109.4 |
| edit lookups K = 1 | 1.85 / 2.17 · 1.86 / 2.27 | 3.75 / 4.69 · 3.68 / 4.25 | 3.48 / 4.25 · 3.39 / 4.11 | 1.43 / 1.84 · 1.40 / 1.84 | 1.75 / 2.17 · 1.40 / 1.85 |
| edit lookups K = 4 | 1.70 / 2.19 · 1.83 / 2.17 | 3.88 / 4.41 · 3.82 / 4.27 | 3.51 / 4.00 · 3.68 / 4.16 | 1.64 / 2.03 · 1.72 / 2.65 | 1.79 / 2.11 · 1.63 / 2.00 |
| edit lookups K = 12 | 2.56 / 3.14 · 2.51 / 3.20 | 6.41 / 7.32 · 5.97 / 7.03 | 5.71 / 6.61 · 6.10 / 7.11 | 2.16 / 3.44 · 2.07 / 3.25 | 2.26 / 4.25 · 2.21 / 3.14 |
| edit publish K = 1 | 0.07 / 0.09 · 0.07 / 0.10 | 0.09 / 0.45 · 0.09 / 0.20 | 0.14 / 1.29 · 0.14 / 1.37 | 0.09 / 0.12 · 0.08 / 0.11 | 0.07 / 0.10 · 0.06 / 0.08 |
| edit publish K = 4 | 0.08 / 1.18 · 0.08 / 2.20 | 1.41 / 1.90 · 1.05 / 2.13 | 1.75 / 2.58 · 1.34 / 2.87 | 0.13 / 0.36 · 0.14 / 0.36 | 0.17 / 14.5 · 0.10 / 0.25 |
| edit publish K = 12 | 0.10 / 2.27 · 0.11 / 3.36 | 0.72 / 5.10 · 0.88 / 4.41 | 0.91 / 4.96 · 1.05 / 7.46 | 0.17 / 0.66 · 0.21 / 0.62 | 0.12 / 15.4 · 0.17 / 18.7 |
| edit build, store total K = 1 (open+lookups+publish+close) | 2.21 / 2.59 · 2.22 / 2.66 | 4.48 / 5.76 · 4.46 / 5.22 | 4.31 / 6.59 · 4.19 / 6.72 | 1.64 / 2.08 · 1.63 / 2.03 | 7.87 / 12.6 · 3.24 / 4.02 |
| edit build, store total K = 4 | 2.13 / 3.54 · 2.22 / 4.12 | 5.39 / 6.27 · 5.22 / 7.67 | 5.52 / 6.60 · 5.31 / 6.92 | 1.97 / 2.37 · 2.06 / 3.02 | 7.48 / 20.9 · 2.13 / 3.45 |
| edit build, store total K = 12 | 3.06 / 5.65 · 3.01 / 6.58 | 7.79 / 11.9 · 7.31 / 12.2 | 7.14 / 11.7 · 7.74 / 13.3 | 2.72 / 4.57 · 2.66 / 4.07 | 3.06 / 20.1 · 3.21 / 22.3 |
| written per edit build K = 1 (KiB, median / mean / max) | 1.0 / 1.8 / 8.7 · 1.0 / 1.8 / 8.7 | 24.1 / 24.6 / 36.2 · 24.1 / 24.6 / 36.2 | 80.1 / 100.7 / 384.1 · 80.1 / 100.7 / 384.1 | 52.1 / 51.0 / 72.1 · 52.1 / 51.5 / 72.1 | 48.2 / 52.1 / 76.2 · 48.2 / 52.5 / 76.2 |
| written per edit build K = 4 | 1.2 / 2.3 / 14.7 · 1.2 / 2.3 / 14.7 | 36.2 / 55.9 / 772.2 · 36.1 / 54.3 / 772.1 | 112.1 / 142.3 / 1360.1 · 112.2 / 140.1 / 1360.1 | 60.1 / 58.9 / 84.1 · 56.1 / 58.7 / 84.1 | 64.2 / 62.4 / 92.2 · 60.2 / 61.9 / 88.2 |
| written per edit build K = 12 | 1.4 / 2.4 / 14.7 · 1.4 / 2.4 / 14.7 | 32.2 / 46.1 / 876.2 · 32.2 / 43.6 / 952.1 | 96.1 / 119.4 / 944.1 · 96.1 / 116.9 / 992.1 | 60.1 / 60.3 / 84.1 · 62.1 / 63.3 / 96.1 | 56.2 / 57.2 / 80.2 · 62.2 / 61.9 / 96.4 |
| lock waits K = 12 (count / ms, all builds) | 54 / 614 · 54 / 871 | 3012 / 766 · 3225 / 818 | 3021 / 771 · 3144 / 794 | 122 / 540 · 141 / 566 | 99 / 1779 · 139 / 1328 |
| syscalls per edit build (whole process) | 170 · 170 | 384 · 384 | 268 · 268 | 152 · 152 | 238 · 238 |
| disk after the fill (MiB, apparent) | 246 · 246 | 315 · 315 | 312 · 310 | 550 · 551 | 544 · 544 |
| disk after the fill (MiB, allocated) | 246 · 246 | 315 · 315 | 312 · 310 | 550 · 551 | 544 · 544 |
| publish per entry, first budget of the fill (µs) | 20.0 · 27.5 | 95.1 · 84.7 | 112.4 · 123.8 | 31.2 · 30.8 | 203.0 · 206.8 |
| publish per entry, last budget of the fill (µs) | 21.3 · 28.4 | 143.0 · 134.9 | 177.0 · 115.1 | 52.8 · 51.3 | 357.7 · 354.5 |
| longest fill batch (ms) | 112.8 · 130.6 | 726.0 · 3929.4 | 1598.2 · 8636.2 | 113.2 · 161.5 | 911.1 · 1048.1 |
| wrong reads | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 |
| errors | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 |
| crashed or failed processes | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 |

All K = 4 and 12 cold builds missed all 5,000 keys. Median cold lock wait was 18.1 · 54.8 ms at K = 4 and
33.0 · 46.2 ms at K = 12. At K = 4 the first writer took 20.0 · 56.3 ms to publish, including just 0.1 ms
waiting. The gate doesn't time individual syscalls; the profiles below cannot attribute that slow run.

### Where the time went

Separate profiles on the same pin, **not** gate samples. Tracing all twelve cold writers made a lock wait
exceed 1 s. So `strace -T` and `-c` below trace just one process at a time. Wall times come from timers around
`pread`, `pwrite` and `fsync` in a temporary bench build and the library's lock counters. `getrusage` and
monotonic timestamps bracket each lookup window and publish. Only `perf record -k mono -e cycles:u -c 61007`
samples within those intervals count, excluding workload generation and the caller's hit checks. Percentages
are approximate shares of user cycles, not wall time. The gate binary has no probes.

**Cold publish.** In alternating before/after tests (30 fresh K = 1 stores and 10 K = 12 groups each):

- When the publish itself creates the store, its new index is all zeros. Reserving positions within the batch
  suffices, and gaps in merged writes are zeros too. No need to read either (a rebuilt index is still read).
  `strace -c`: 5,441 → 10 `pread64` calls at K = 1, including two at startup and eight occupancy samples. The 5,000 free-slot reads alone cost 5.80 ms before. Skipping
  those reads and unnecessary merge reads took K = 1 publish from 19.37 to 13.17 ms.
- Later writers at K = 12 recheck all 5,000 keys under the lock, even though most hit. They now gather home
  slots in 64 KiB chunks from the writable descriptor, preserving input order, then probe collisions as usual. This
  trades 5,000 small reads for 128 bulk reads plus collisions. We only do it for batches dense enough to read
  at most 128 slots per key on average. With one-slot probes and fingerprint reuse, median later-writer lock
  hold fell from 7.12 to 4.30 ms, publish including wait from 55.96 to 40.58 ms. No writer mapping or sync
  change. The 1 ms retry cap keeps the existing 1 s deadline; the earlier 50 ms backoff could starve a filler.

Final build, separate cold profiles (25 stores at K = 1, eight groups at K = 12). Medians in ms, not additive;
the `pwrite` columns separate large segment appends from smaller writes to the index and manifest.

| writer | publish | outside lock, excluding wait | wait | held | fsync count / ms | bulk reads count / ms | free-slot reads count / ms | segment pwrite | other pwrites |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| K = 1 | 13.44 | 4.10 | 0.04 | 9.25 | 4 / 3.29 | 0 | 0 | 0.57 | 3.97 |
| K = 12, first | 16.34 | 6.54 | 0.12 | 9.65 | 4 / 3.42 | 0 | 0 | 0.52 | 4.04 |
| K = 12, later | 43.64 | 6.28 | 32.52 | 4.49 | 0 | 128 / 0.75 | 400 / 0.24 | 0.06 | 0.80 |

Each K = 12 group also had one later writer roll: three syncs costing 2.38 ms, not visible in the median.
Creation's four syncs varied: 10.54 ms in the K = 1 `strace -T` sample. K = 1 had 433 `pwrite64` calls; a
traced later K = 12 writer had 328 `pwrite64` and 633 `pread64` calls in `strace -c`. `mix32` / hardware
CRC32C / `memmove` accounted for 15 / 17 / 14% of publish user cycles at K = 1 and 14 / 24 / 13% (first) or
17 / 23 / 17% (later) at K = 12. These include hashing and copying values before locking, and rechecking
hits under the lock; `memmove` includes smaller metadata copies too.

**Lookups.** Most small-store hits need just the home slot. In an isolated alternating test, copying one slot
instead of four per probe step took 1.94 → 1.89 ms for small and 1.99 → 1.84 ms for edit lookups (120 of
each at K = 1). Longer probe chains now need more calls. In the final build's profiles:

| workload | ms | copy | mix32 | CRC32C | minor faults | system ms |
|---|---:|---:|---:|---:|---:|---:|
| kstash small | 1.93 | 19% | 22% | 16% | 154 | 0.19 |
| LMDB small | 1.53 | 22% | — | — | 87 | 0.17 |
| kstash edit K = 1 | 1.97 | 18% | 22% | 16% | 154 | 0.19 |
| LMDB edit K = 1 | 1.54 | 22% | — | — | 89 | 0.16 |
| kstash edit K = 12 | 2.81 | 19% | 20% | 15% | 164 | 0.19 |
| LMDB edit K = 12 | 2.48 | 17% | — | — | 247 | 0.19 |

Medians over 120 fresh processes per row (240 at K = 12); percentages of user cycles as above. The system
column includes fault handling, not just explicit calls. `strace` inside the K = 1 lookup windows found only
one `openat`, `fstat` and `mmap` of a segment for kstash and no store syscalls for LMDB. The index and LMDB's
data file were mapped at open. No per-key syscalls. LMDB spent 35% in node search alone. kstash spent 13%
in the mapped read path outside the copy at K = 1; even on success the generated code stores and reloads the
I/O result through the stack. The two checksums together cost about 38% of user cycles, more than the gap.
