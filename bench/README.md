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

- `kstash`: no syncs at creation. Until the first roll or rebuild the entire store may be lost. Syncs the
  initial index on the first roll if still in use, each replacement index at rebuild, the manifest and
  directory at each roll or rebuild, and sealed segments only with `KSTASH_SYNC_SEAL` (`DESIGN.md` §11).
  Lost entries read as misses.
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
  polls: count = sleeps; the others count waits > 50 µs, including kstash's rechecks while waiting).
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

2026-12-13 01:03, AMD Ryzen 5 8600G (6 cores, 12 threads), NVMe, `/var/tmp` on btrfs, Fedora 43, SQLite 3.50.2,
Kova e3cc604db (`--release`). `nice -n 10 bench/gate.py kstash sqlite sqlite16k lmdb mdbx`, defaults, 256 MiB,
519 s. `uptime` before: 5.40 / 3.92 / 2.53, just after a separate race suite finished. One-minute load after
backends: 3.6–4.9. A RAID check ran on separate disks; 5 s CPU samples found no other heavy user process.
Cells: run 1 · run 2 (reverse backend order).

**Strict gate: fail.** The harness reports three failures, all in run 2:

- **SQLite: pass.** kstash beat both page sizes on every judged row in both runs: lookups, open, cold publish,
  edit lookups, publish and total, bytes written, syscalls, disk, fill throughput and longest batch.
- **LMDB: pass on all three all-hit rows and K = 12 edits; fail on K = 1 and 4 edits.** In run 1 kstash won
  every lookup row. In run 2 the two losing medians were 1,963 vs 1,962.5 µs and 1,607 vs 1,573 µs respectively.
  Both gaps (≤ 2.2%) are consistent with the mapped-read costs below, but the profile does not establish
  that compiler overhead alone explains either difference.
- **Space and writes: pass.** Apparent and allocated disk 246 MiB, below the 281.6 MiB limit. Mean bytes written
  per edit 1,794 / 2,361 / 2,432 at K = 1 / 4 / 12 in each run, below 4,096 B. Max 14.7 KiB.
- **Correctness and process exits:** zero wrong reads, all-hit misses or reported operation errors across the
  matrix. No kstash process failed. Two libmdbx edit processes exited 2 on open (`lck_seize`, error 11,
  `Resource temporarily unavailable`); their samples are absent. This fails the all-backend process check.

| | kstash | sqlite | sqlite16k | lmdb | mdbx |
|---|---|---|---|---|---|
| lookups, 5k-entry store (ms, fresh process, median (min)) | 1.97 (1.72) · 1.66 (1.43) | 4.07 (3.80) · 4.11 (3.74) | 3.45 (3.19) · 3.60 (3.19) | 2.34 (1.95) · 2.17 (1.88) | 1.62 (1.42) · 2.10 (1.22) |
| lookups, full store, scattered | 5.74 (5.59) · 6.12 (5.26) | 17.1 (16.7) · 17.3 (16.7) | 15.9 (14.9) · 14.1 (13.6) | 8.33 (7.94) · 8.35 (8.01) | 7.40 (6.75) · 6.69 (6.28) |
| lookups, full store, published together | 2.56 (2.10) · 2.51 (2.34) | 12.8 (11.5) · 11.3 (10.5) | 8.27 (6.82) · 7.50 (6.69) | 8.38 (7.98) · 8.40 (7.88) | 7.62 (6.92) · 7.64 (6.75) |
| open, 5k-entry store (ms, median (min)) | 0.12 (0.10) · 0.10 (0.09) | 0.41 (0.35) · 0.43 (0.37) | 0.35 (0.33) · 0.38 (0.33) | 0.07 (0.06) · 0.07 (0.06) | 5.92 (5.37) · 1.91 (1.35) |
| open, full store, scattered | 0.11 (0.10) · 0.11 (0.10) | 0.40 (0.39) · 0.40 (0.39) | 0.43 (0.41) · 0.40 (0.36) | 0.06 (0.06) · 0.06 (0.05) | 1.40 (1.33) · 1.62 (1.49) |
| open, full store, published together | 0.10 (0.10) · 0.11 (0.09) | 0.43 (0.38) · 0.39 (0.35) | 0.41 (0.34) · 0.38 (0.34) | 0.07 (0.06) · 0.07 (0.06) | 1.86 (1.22) · 8.62 (5.50) |
| misses in all-hit builds (small / scattered / together) | 0 / 0 / 0 · 0 / 0 / 0 | 0 / 0 / 0 · 0 / 0 / 0 | 0 / 0 / 0 · 0 / 0 / 0 | 0 / 0 / 0 · 0 / 0 / 0 | 0 / 0 / 0 · 0 / 0 / 0 |
| cold publish K = 1 (ms, median / p95) | 5.65 / 5.83 · 5.84 / 9.07 | 33.4 / 36.6 · 34.5 / 40.8 | 21.5 / 22.3 · 20.7 / 21.7 | 8.51 / 8.90 · 8.82 / 9.80 | 9.03 / 9.34 · 9.41 / 10.6 |
| cold publish K = 4 | 10.8 / 13.8 · 11.0 / 13.9 | 31.2 / 35.3 · 34.3 / 37.2 | 29.6 / 37.1 · 28.3 / 33.5 | 14.3 / 20.2 · 16.1 / 22.5 | 15.1 / 25.6 · 16.3 / 26.5 |
| cold publish K = 12 | 18.3 / 37.5 · 21.0 / 79.5 | 51.7 / 76.8 · 51.5 / 83.4 | 51.7 / 82.7 · 41.3 / 71.8 | 31.8 / 57.2 · 31.5 / 54.9 | 54.0 / 107.0 · 57.1 / 113.0 |
| edit lookups K = 1 | 1.80 / 2.12 · 1.96 / 2.17 | 4.21 / 5.03 · 3.96 / 4.64 | 3.98 / 4.36 · 3.60 / 4.24 | 1.88 / 2.42 · 1.96 / 2.31 | 1.98 / 2.49 · 1.71 / 2.57 |
| edit lookups K = 4 | 1.49 / 1.81 · 1.61 / 2.06 | 4.09 / 5.30 · 4.11 / 5.29 | 3.87 / 4.44 · 4.01 / 4.58 | 1.98 / 2.39 · 1.57 / 1.99 | 1.74 / 1.96 · 1.94 / 2.45 |
| edit lookups K = 12 | 2.36 / 2.90 · 2.22 / 2.78 | 6.56 / 7.39 · 6.28 / 7.78 | 6.09 / 7.15 · 6.27 / 6.93 | 2.71 / 3.67 · 2.68 / 3.68 | 2.65 / 4.05 · 2.73 / 3.96 |
| edit publish K = 1 | 0.07 / 0.10 · 0.09 / 0.12 | 0.12 / 0.20 · 0.11 / 0.32 | 0.19 / 1.11 · 0.15 / 1.59 | 0.09 / 0.13 · 0.09 / 0.13 | 0.07 / 0.10 · 0.07 / 0.10 |
| edit publish K = 4 | 0.07 / 1.16 · 0.07 / 1.14 | 1.40 / 1.89 · 1.47 / 4.70 | 1.56 / 2.15 · 1.59 / 3.41 | 0.14 / 0.44 · 0.12 / 0.27 | 0.14 / 1.10 · 0.13 / 0.99 |
| edit publish K = 12 | 0.10 / 1.20 · 0.11 / 2.25 | 0.80 / 5.18 · 0.93 / 6.17 | 1.04 / 7.65 · 0.57 / 6.66 | 0.14 / 0.43 · 0.15 / 0.66 | 0.13 / 20.1 · 0.12 / 17.8 |
| edit build, store total K = 1 (open+lookups+publish+close) | 2.03 / 2.40 · 2.21 / 2.46 | 5.10 / 6.06 · 4.75 / 5.79 | 4.93 / 5.89 · 4.46 / 6.01 | 2.13 / 2.68 · 2.20 / 2.56 | 3.72 / 8.36 · 3.81 / 4.80 |
| edit build, store total K = 4 | 1.73 / 3.11 · 1.90 / 2.87 | 5.65 / 7.16 · 5.77 / 9.77 | 5.74 / 6.86 · 5.87 / 7.73 | 2.35 / 2.82 · 1.87 / 2.33 | 3.31 / 4.01 · 3.40 / 4.56 |
| edit build, store total K = 12 | 2.70 / 4.34 · 2.57 / 4.45 | 8.00 / 11.9 · 7.88 / 13.0 | 7.77 / 14.1 · 7.37 / 13.3 | 3.14 / 5.18 · 3.14 / 5.79 | 3.49 / 24.0 · 3.48 / 25.3 |
| written per edit build K = 1 (KiB, median / mean / max) | 1.0 / 1.8 / 8.7 · 1.0 / 1.8 / 8.7 | 24.1 / 24.6 / 36.2 · 24.1 / 24.6 / 36.2 | 80.1 / 100.7 / 384.1 · 80.1 / 100.7 / 384.1 | 52.1 / 51.2 / 72.1 · 52.1 / 50.7 / 72.1 | 48.2 / 52.2 / 76.2 · 48.2 / 51.4 / 76.2 |
| written per edit build K = 4 | 1.2 / 2.3 / 14.7 · 1.2 / 2.3 / 14.7 | 36.2 / 56.5 / 768.3 · 40.2 / 57.8 / 756.1 | 112.1 / 141.5 / 1312.1 · 112.1 / 141.1 / 1056.1 | 60.1 / 58.7 / 84.1 · 58.1 / 58.3 / 88.1 | 60.2 / 62.6 / 92.2 · 64.2 / 63.3 / 88.2 |
| written per edit build K = 12 | 1.4 / 2.4 / 14.7 · 1.4 / 2.4 / 14.7 | 32.2 / 45.6 / 904.2 · 32.2 / 43.3 / 956.2 | 96.1 / 115.7 / 896.1 · 96.1 / 116.3 / 832.1 | 64.1 / 62.4 / 96.1 · 64.1 / 62.9 / 92.1 | 56.2 / 57.7 / 84.2 · 60.2 / 61.4 / 100.2 |
| lock waits K = 12 (count / ms, all builds) | 39 / 277 · 51 / 699 | 3012 / 770 · 3077 / 782 | 3158 / 811 · 2707 / 689 | 55 / 576 · 85 / 550 | 78 / 1310 · 56 / 1375 |
| syscalls per edit build (whole process) | 170 · 170 | 384 · 384 | 268 · 268 | 152 · 152 | 238 · 238 |
| disk after the fill (MiB, apparent) | 246 · 246 | 319 · 317 | 310 · 312 | 549 · 549 | 544 · 544 |
| disk after the fill (MiB, allocated) | 246 · 246 | 319 · 317 | 310 · 312 | 549 · 549 | 544 · 544 |
| publish per entry, first budget of the fill (µs) | 19.5 · 36.0 | 108.4 · 97.8 | 126.8 · 127.3 | 32.6 · 32.5 | 199.8 · 208.3 |
| publish per entry, last budget of the fill (µs) | 20.4 · 31.6 | 145.3 · 148.2 | 175.3 · 168.5 | 55.5 · 53.3 | 373.4 · 361.0 |
| longest fill batch (ms) | 112.2 · 182.4 | 1184.2 · 945.2 | 997.0 · 1772.9 | 110.9 · 114.1 | 819.7 · 896.2 |
| wrong reads | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 |
| errors | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 |
| crashed or failed processes | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 2 |

All kstash cold builds missed all 5,000 keys. Median time awaiting the lock, including rechecks, was
4.33 · 4.27 ms at K = 4 and 10.57 · 11.63 ms at K = 12. In run 2 the slowest K = 12 cold publish spent
72.89 of its 82.31 ms awaiting the lock. The gate does not time individual syncs.

### Where the time went

**Cold publish.** Separate from the gate: alternate two release executables on fresh stores, reversing order
on each pair. 30 pairs at K = 1, 12 at K = 4, 10 at K = 12. Each worktree runs as a fresh process. Median ms
per process, including contention. Each row compares just that change against the preceding implementation;
the last pairs both endpoints directly. Compare within rows: in particular, sync time varies between sessions.

| change | K = 1 | K = 4 | K = 12 |
|---|---:|---:|---:|
| defer creation barriers | 20.01 → 9.46 | 21.72 → 16.67 | 39.77 → 35.47 |
| discard verified hits while waiting | 9.51 → 9.54 | 16.86 → 14.22 | 35.62 → 26.89 |
| smaller first index, grow to the rebuild floor | 9.54 → 5.99 | 14.55 → 10.36 | 26.79 → 20.01 |
| reserve batch metadata, skip probes without an index | 5.76 → 5.44 | 10.48 → 10.26 | 20.97 → 19.40 |
| all four | 14.92 → 5.81 | 23.73 → 10.39 | 41.88 → 19.51 |

- Creation has no earlier work to protect. Keep the atomic manifest rename; drop all four syncs. The first
  roll syncs the initial index before switching manifests, unless a rebuild has replaced and synced it already.
  Power loss before that switch can lose the whole epoch (`DESIGN.md` §11). At K = 1 `strace -c` now sees
  three `pwrite64` calls (manifest, segment, index), down from 433, and no `fsync`.
- Waiters can verify shared records in parallel. After each busy 3 ms interval they refresh as readers and
  compact the batch; only surviving keys need the locked recheck. A fully redundant batch needs no lock if
  there are no promotions. These worktrees have private keys, so they generally still need it. Median K = 12
  time awaiting the lock, **including** these checks: 30.81 → 11.60 ms across all four changes.
- One sequential 8 MiB image instead of merged slot writes wasn't worth it. At K = 1 it took 9.19 vs 9.37 ms
  and wrote 13.90 vs 11.38 MB including records; at K = 4 and 12 it took 18.84 and 31.47 vs 14.39 and 27.04 ms.
  With 1 MiB of slots the same merge rule already gives a single index write and just 6.56 MB in total.
  On later writers, closer slots mean more gap bytes copied but fewer calls (K = 12 median 573 → 925 kB,
  331 → 84 writes). Bigger initial batches can start larger.
- Simply lowering the rebuild floor to 1 MiB took four rebuilds (2, 4, 8, 16 MiB) in the 4.7-budget fill.
  One scattered trial starting at 4 MiB and growing at ¾ occupancy failed the all-hit check (the experimental
  script didn't distinguish a miss from an error or wrong hit); two repeat trials passed.
  Instead, grow the small table at ½ occupancy directly to the existing budget-based floor. Keep the ¼-size
  shrink threshold. In two opposite-order pairs against an 8 MiB start, scattered lookups were 5.57 · 5.60 vs
  5.62 · 5.56 ms, with no misses. Longest fill batches were 83 · 99 vs 82 · 96 ms. First-budget µs/entry:
  20.9 · 20.3 vs 18.8 · 20.6; last: 23.6 · 22.2 vs 20.8 · 23.8. The extra rebuild costs writes: two rebuilds
  (8 + 16 MiB of slots) vs one (16 MiB), ~1,618 vs ~1,587 MiB total across the fillers (sampled `wchar`).
  A separate trace of `pwrite` between index growth and sync confirmed the rebuild byte counts.
- Before locking at K = 1, temporary monotonic timers around each part of record preparation (40 fresh
  processes, medians, timer overhead included) measured 4.33 ms: 2.49 appending header, key, value and padding
  to the batch, 0.97 computing both checks, 0.30 fingerprinting and deduplicating, 0.30 growing the record list,
  0.15 probing the absent index. Reserving the entire byte buffer barely changed serialization (2.43 ms), and
  would allocate for duplicates and rejected values. Reserve metadata instead. The gate binary has no added
  instrumentation.

**Lookups.** The smaller index also reduces the working set. The direct endpoint pairs took 2.38 → 1.89 ms
for small-store hits and 2.27 → 1.84 ms for a first edit at K = 1. For context, profiles of the same read path
on the **8 MiB** index follow. `getrusage` and monotonic timestamps bracketed each lookup window. Only
`perf record -k mono -e cycles:u -c 61007` samples in those windows count, excluding workload generation and
caller verification. Percentages are approximate shares of user cycles, not wall time.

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
