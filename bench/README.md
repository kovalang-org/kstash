# bench

The Kova build-cache workload against kstash, SQLite, LMDB and libmdbx: the bench behind the gate in `DESIGN.md` §16.6. A compiler caches each function body's compiled output under a hash of its inputs; every build is a fresh process that looks up all its bodies, compiles the misses and publishes them, while other worktrees' builds do the same on the same store.

## Run

```sh
tools/kova build --release
bench/smoke.sh          # C API: link both libraries, write and reopen each other's stores in fresh processes
bench/build.sh          # fetches LMDB 0.9.36 (git tag, commit pinned) + libmdbx 0.14.4 (sha256 pinned), builds bench/build/bench
bench/gate.py           # sqlite sqlite16k lmdb mdbx: ~11 min, prints the table below; raw rows in bench/results/
bench/gate.py kstash sqlite sqlite16k lmdb mdbx    # + the verdict (Win rule)
```

Needs Linux (`/proc`, `du`, `findmnt`), `zig` 0.17, system `libsqlite3`, `git`, `curl`, `tar` with xz, `sha256sum`, `python3`; `strace` for the syscall row (required for a passing verdict). The kstash backend links `kova-out/release/libkstash.a` and translates its `kstash.h` (`tools/kova build --release` first, then `build.sh`; `KSTASH_OUT=<dir>` points elsewhere); without them a stub stands in and the backend refuses to open. `gate.py --runs --reps --colds --edits --fillx --mib` shrink a run for a quick check.

The host is shared: `gate.py` runs under `nice 10`, starts at most 12 store processes at once, keeps stores in `/var/tmp/kstash-bench.*` and deletes each after its step, and all of them on failure, Ctrl-C or `SIGTERM`. A build or fill process that fails or crashes is reported with its exit status or signal, counted in the "crashed or failed processes" row, and makes `gate.py` exit non-zero. A failed verdict also exits non-zero.

`bench/build/bench build|fill key=value…` runs one process by hand; the keys are `Opts` in `bench.zig`. `python3 bench/test_gate.py` tests the comparisons without running the gate. With `build/bench` present it also forces transient and persistent libmdbx open conflicts on a temporary store.

## Put replay

After the release build, run `nice -n 10 bench/replay.sh`. This separate microbenchmark measures process CPU around `kstash_put_many` only, including any helper threads. `wait` and `held` are elapsed times from the lock counters, not CPU. Each row starts a new process with a 1 GiB budget, a 50 ms lock timeout and no flags. `fresh` starts empty; `append` reopens a store seeded with 4,096 other keys. All records must be written without rolls or rebuilds.

The four synthetic streams have mostly sub-KiB values, some around 8 KiB and a few near 1 MiB. Splitting at 4,096 records or three maximum values gives 1, 1, 3 and 10 calls respectively. `SMALL=1` substitutes 64-byte values with the same keys and call boundaries to separate fixed costs from payload work. For a single row, compile `replay.c` as in the script and run `replay EMPTY_DIR 9518 fresh`. A profiler around that command also counts data generation, open and close.

## Workload

- **Keys**: 32 bytes, Blake3 of the body's module's dependency state and the body's text.
- **Values**: 1.3 × the code size of a body of a real Kova program + 100 B, clamped to 200 B–16 KiB: median 423 B, mean 1,029 B, max 12 KiB (`code-sizes.txt`). A value is a pure function of its key, so every hit is checked: exactly the bytes put, or it counts as a wrong read.
- **A build**: 5,000 bodies in 250 modules. One process: open the store, look up all 5,000 keys, check the hits, compute the misses (untimed), publish them in one batch, close. Values come back through a 1 MiB buffer, as kstash's `get_many` hands them out: a backend answers keys until the next value doesn't fit, the caller consumes the buffer (the check, untimed) and asks for the rest.
- **Worktrees**: K = 1, 4, 12 at once on one store; each runs a cold build, then 20 edit builds (1–3 bodies change each). About 10% of modules are private to a worktree (their dependency state differs). Each cold build publishes 5,000 entries if it reads an empty store, about 500 if another worktree has published first.
- **Stores** (budget 256 MiB): *small*: one cold build's 5,000 entries. *Full, scattered*: 4 fillers write 0.8 budget of entries with the build's 5,000 spread evenly among them, then all-hit builds. *Fill*: 4 fillers write 4.7 budgets in batches of 500 (evicting from about the first budget on), then a cold build and all-hit builds of its entries, published together.

## Backends

| | store | configuration |
|---|---|---|
| `kstash` | this repository, C API (`DESIGN.md` §14) | defaults; budget = `mib` |
| `sqlite` | system libsqlite3, one WAL database: `e(key PRIMARY KEY, value, used)` + index on `used`, `meta` (the byte counter) | 4 KiB pages, `synchronous=NORMAL`, `mmap_size` 4 × budget, busy handler sleeps 200 µs, no automatic checkpoint at close, WAL truncation past 1 MiB (below) |
| `sqlite16k` | the same, 16 KiB pages | the same |
| `lmdb` | LMDB 0.9.36, tables `e`, `lru`, `meta` | `MDB_NOSYNC`, readahead on, map 64 GiB |
| `mdbx` | libmdbx 0.14.4, same tables | `MDBX_SAFE_NOSYNC`, readahead on, close without sync; grows by 16 MiB, shrinks when 64 MiB are free |

Neither SQLite nor LMDB/libmdbx bound their size or evict, so the bench adds what a user would: a byte counter (value + 40 B per entry), eviction of the least recently used down to 95% of the budget when a publish passes it, and a hit's last-used time rewritten when it is over an hour old. Each runs in the configuration that was fastest on this workload (`gate.py` `CONFIG`); none of them syncs per publish, as kstash doesn't.

SQLite's WAL: by default the last connection to close checkpoints and deletes the WAL (3 `fdatasync`s, ~2.5 ms per build: with one build at a time, every build is the last out). Turning that off alone is worse: the next first opener rebuilds the WAL index from the WAL, forgets what was already checkpointed, and every commit's autocheckpoint copies the whole WAL again (measured: 8.8 ms and 6.4 MiB written per edit build). So the bench turns off the last-close checkpoint (`SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE`), keeps autocheckpoint, and checks the WAL size after a write commit and at close. Over 1 MiB it tries `wal_checkpoint(TRUNCATE)` without the busy handler. It can copy pages and sync, but doesn't wait for readers or writers: a later commit or close retries. This is a threshold, not a hard bound. The process doing the work pays the time (publish or close) and writes, even for pages from earlier builds. Edit build, store total, K = 1: 7.5 → 4.5 ms; K = 12 unchanged. The counter row is created once, not inserted (ignored) at every open, which took the writer lock (open p95 at K = 12: 3.0 → 0.4 ms).

libmdbx opens: `lck_seize` can acquire a shared lock on the lock file but exhaust its three nonblocking attempts to lock the process's byte in the data file. This can happen even on an existing store. Reproduced by holding a shared lock on byte 0 of `mdbx.lck` and an exclusive lock on `mdbx.dat`: a 50 ms hold gave `lock-against-without-lck`, `EAGAIN`, exit 2. On **only** `EAGAIN` from `mdbx_env_open`, the bench now discards the failed environment, sleeps 1 ms and starts over. An `EAGAIN` after one second fails the process; this bounds retries, not time inside a library call. No pre-open or process restart. For builds, all attempts and sleeps count toward open, not lookup; `wchar` includes even libmdbx's stderr writes. Fill times only batches, not open, for every backend. The same test took 56 ms to open with 5,000 correct hits; a 1.2 s hold still failed.

Durability after power loss or OS crash:

- `kstash`: no syncs at creation. Until the first roll or rebuild the entire store may be lost. Syncs the initial index on the first roll if still in use, each replacement index at rebuild, the manifest and directory at each roll or rebuild, and sealed segments only with `KSTASH_SYNC_SEAL` (`DESIGN.md` §11). Lost entries read as misses.
- `sqlite`, `sqlite16k`: `synchronous=NORMAL`: most commits don't sync. Checkpoints sync the WAL and database; reusing the WAL can sync its header. Recent commits may be lost; the database stays consistent.
- `lmdb`: `MDB_NOSYNC` without `MDB_WRITEMAP` never syncs: a system crash may lose recent commits or corrupt the database. Weaker than kstash, so its write numbers are a conservative bar.
- `mdbx`: `MDBX_SAFE_NOSYNC` can still sync under space pressure. A system crash rolls back to the last synced commit. No explicit threshold: `MDBX_opt_sync_bytes` (`syncbytes=8388608`) didn't give one sync per 8 MiB here. On reopening an unsynced store with no other openers, libmdbx reinitializes the lock file and counts the whole used database as unsynced. At K = 1, edits 2–10 all synced the data file (edit publish 0.09 → 1.4 ms). A 64 MiB-budget fill ended at 144 MiB with or without it.

## Rows

All times are per build process, warm page cache (no cold-cache row). Each cell is "run 1 · run 2": `gate.py` runs the whole matrix twice, the backends in reverse order the second time. Within a run: "median (min)" over 15 all-hit builds, "median / p95" over all builds of the step.

- **lookups**: looking up the build's 5,000 keys and copying the values out, open excluded.
- **open**: opening the store in a fresh process. SQLite's open includes `CREATE … IF NOT EXISTS` (which loads the schema), the counter-row check and preparing its statements.
- **misses in all-hit builds**: should be 0; more means the store lost entries it had room for.
- **cold publish**: publishing a worktree's first build's misses, lock waits included. K = 1: 5 fresh stores, one cold build each.
- **edit lookups / publish**: the 20 × K edit builds (K = 1: 100, over the 5 stores).
- **edit build, store total**: open + lookups + publish + close of an edit build: what the store adds to it.
- **written per edit build**: bytes passed to write syscalls (`wchar` of the process, before open to after close). Median / mean / max, including the extra traced edit at K = 1. Writes through a writable shared mapping wouldn't show, so each build fails if, after its publish, it holds one of anything but a lock or shared-memory file (`-shm`, `.lck`, `lock.mdb`, `.lock`).
- **lock waits**: waits for the writer lock and their total, over all builds of K = 12 (SQLite's busy handler polls: count = sleeps; the others count waits > 50 µs, including kstash's rechecks while waiting).
- **syscalls per edit build**: `strace -f -c` of one extra K = 1 edit (libc start and exit included); excluded from timing samples.
- **disk after the fill**: `du` of the store after writing 4.7 budgets (the budget is 256 MiB).
- **publish per entry**: median of time / entries over each filler's 10,000-entry windows (last may be shorter) ending within its first or last share of a budget. Each filler's last batch includes its close, so a retried checkpoint counts. **Longest fill batch** is the maximum across all four fillers.
- **wrong reads**: hits whose bytes differ from what was put, over every build. Must be 0.
- **errors**: failed calls (lock timeouts included).
- **crashed or failed processes**: non-zero exits, signals, incomplete fills and worker exceptions. Must be 0.

## Win rule

`gate.py` prints the bench verdict when `kstash` is among the backends (`--candidate` names another). For the gate (`DESIGN.md` §16.6), use the defaults and run all backends in one session. In **each** run:

- Lower is better. Beat both SQLite configurations strictly on all timing, written, syscall, disk and fill rows; also beat LMDB on lookups, including edit lookups. Compare unrounded medians where shown, the single value otherwise (including the longest fill batch). Min, p95 and lock waits are diagnostic; no speed bar for libmdbx.
- Both apparent and allocated disk ≤ 1.1 × budget for kstash. Mean `wchar` ≤ 4,096 B per edit build for each K in each run; max reported. This includes the values themselves: some edits exceed 4 KiB in payload alone.
- No misses in all-hit builds, wrong reads, errors or failed processes. Missing comparisons fail, including a missing run, required backend or syscall count. The separate correctness suites must also have zero wrong reads.

Medians vary by 5–12× between sessions on a loaded host (the fill rows most); requiring at least two runs, in opposite orders, keeps one quiet or noisy stretch from deciding a win.

## Differences from the original build-cache harness

This is a copy of the Kova build-cache workload's harness, cut down to the store comparison:

- `build` runs a fresh process per build like the original's `open` mode, not its long-lived `run` mode. Defaults here: 5,000 bodies, 250 modules, 256 MiB. SQLite's `walcap` is in KiB, not MiB.
- Values come back through a 1 MiB caller buffer with `get_many`'s contract, not one reused value buffer or all ~5 MB at once (packing everything timed memcpy: LMDB 4.0 vs 1.7 ms); one read transaction per build on SQLite, LMDB and libmdbx.
- Every hit is checked against the bytes put (`wrong`), untimed; the fill can scatter a build's entries (`scatter=`).
- LMDB runs without `MDB_WRITEMAP`: with it, LMDB writes through a writable shared mapping and the written-bytes metric can't see those writes (the bench now fails such a build). Stock LMDB, without the original's page-size patch.
- No cold-cache row: warm page cache only.
- Dropped: the original's file-per-entry and pack-file backends, including those tied to the compiler's store, its crash, verify, pin and hold modes (kstash's crash and race suites are in its tests), and its stat tools.

## Results

2026-12-13 02:15, AMD Ryzen 5 8600G (6 cores, 12 threads), NVMe, `/var/tmp` on btrfs, Fedora 43, SQLite 3.50.2, Kova e3cc604db (`--release`). `nice -n 10 bench/gate.py kstash sqlite sqlite16k lmdb mdbx`, defaults, 256 MiB, 533 s. `uptime` before: 2.02 / 3.39 / 4.41. No concurrent soak, tests or compiler builds detected at start. A RAID check ran on separate disks. One-minute load after backends: 2.0–5.4. Cells: run 1 · run 2 (reverse backend order).

**Strict gate: pass.** No failing cells in either run. No adjustment for compiler overhead.

- **SQLite: pass.** kstash beat both page sizes on every judged row: lookups, open, cold publish, edit lookups, publish and total, bytes written, syscalls, disk, fill throughput and longest batch.
- **LMDB: pass.** Faster on small, scattered and together lookups and at every edit concurrency. The narrowest lead was 138 µs (run 2, K = 1: 1,921.5 vs 2,059.5 µs).
- **Space and writes: pass.** Apparent and allocated disk 246 MiB, below the 281.6 MiB limit. Mean bytes written per edit 1,794 / 2,361 / 2,432 at K = 1 / 4 / 12 in each run, below 4,096 B. Max 14.7 KiB.
- **Correctness and process exits: pass.** No all-hit misses, wrong reads, errors or failed processes on any backend, including libmdbx. No libmdbx lock error appeared in build logs (successful fillers' stderr isn't logged); the forced conflict test above exercised the retry.

| | kstash | sqlite | sqlite16k | lmdb | mdbx |
|---|---|---|---|---|---|
| lookups, 5k-entry store (ms, fresh process, median (min)) | 1.65 (1.46) · 2.03 (1.97) | 4.19 (3.96) · 3.95 (3.80) | 3.25 (3.02) · 3.58 (3.32) | 2.09 (1.80) · 2.60 (2.22) | 2.15 (1.95) · 2.63 (2.27) |
| lookups, full store, scattered | 5.35 (5.11) · 5.84 (5.57) | 18.5 (17.1) · 19.7 (18.0) | 18.7 (18.0) · 15.5 (14.8) | 10.8 (9.86) · 9.33 (8.87) | 9.18 (7.81) · 8.74 (7.40) |
| lookups, full store, published together | 2.23 (2.06) · 2.77 (2.58) | 14.7 (14.3) · 12.6 (12.1) | 9.56 (8.40) · 9.13 (7.98) | 8.31 (8.07) · 7.69 (7.34) | 8.40 (7.24) · 8.36 (7.29) |
| open, 5k-entry store (ms, median (min)) | 0.10 (0.09) · 0.13 (0.10) | 0.43 (0.38) · 0.41 (0.36) | 0.34 (0.31) · 0.39 (0.35) | 0.07 (0.06) · 0.08 (0.06) | 5.30 (5.18) · 2.19 (1.35) |
| open, full store, scattered | 0.10 (0.10) · 0.11 (0.10) | 0.39 (0.38) · 0.43 (0.41) | 0.50 (0.47) · 0.43 (0.41) | 0.07 (0.06) · 0.06 (0.06) | 1.55 (1.47) · 5.54 (5.17) |
| open, full store, published together | 0.10 (0.09) · 0.11 (0.10) | 0.45 (0.42) · 0.42 (0.39) | 0.47 (0.40) · 0.44 (0.40) | 0.07 (0.06) · 0.07 (0.06) | 1.77 (1.31) · 1.58 (1.34) |
| misses in all-hit builds (small / scattered / together) | 0 / 0 / 0 · 0 / 0 / 0 | 0 / 0 / 0 · 0 / 0 / 0 | 0 / 0 / 0 · 0 / 0 / 0 | 0 / 0 / 0 · 0 / 0 / 0 | 0 / 0 / 0 · 0 / 0 / 0 |
| cold publish K = 1 (ms, median / p95) | 5.84 / 5.99 · 5.62 / 6.06 | 33.0 / 34.6 · 35.2 / 35.5 | 22.4 / 23.3 · 22.7 / 23.7 | 8.27 / 9.72 · 8.60 / 9.30 | 8.55 / 9.95 · 9.78 / 9.95 |
| cold publish K = 4 | 9.30 / 13.3 · 10.2 / 13.0 | 31.3 / 35.0 · 30.8 / 34.8 | 29.1 / 38.7 · 30.2 / 36.2 | 14.8 / 20.7 · 14.4 / 20.2 | 15.7 / 43.6 · 17.3 / 28.3 |
| cold publish K = 12 | 20.4 / 34.2 · 18.9 / 664.0 | 53.3 / 79.8 · 52.9 / 85.1 | 51.4 / 76.5 · 40.0 / 70.2 | 32.4 / 56.9 · 35.3 / 60.9 | 82.4 / 151.7 · 59.0 / 110.9 |
| edit lookups K = 1 | 1.82 / 2.09 · 1.92 / 2.25 | 4.09 / 4.76 · 4.21 / 4.75 | 4.06 / 4.92 · 4.11 / 4.50 | 2.01 / 2.90 · 2.06 / 2.72 | 2.18 / 2.79 · 2.57 / 2.88 |
| edit lookups K = 4 | 1.54 / 2.00 · 1.68 / 1.99 | 4.30 / 5.25 · 4.19 / 4.73 | 3.67 / 4.09 · 4.23 / 4.83 | 2.01 / 2.30 · 2.14 / 2.70 | 2.03 / 2.37 · 1.96 / 2.38 |
| edit lookups K = 12 | 2.38 / 2.96 · 2.41 / 2.82 | 6.84 / 8.31 · 7.00 / 10.3 | 12.0 / 26.0 · 6.58 / 8.38 | 2.90 / 5.74 · 2.83 / 5.46 | 2.68 / 4.72 · 2.71 / 4.25 |
| edit publish K = 1 | 0.07 / 0.11 · 0.08 / 0.10 | 0.12 / 0.18 · 0.12 / 0.22 | 0.18 / 3.79 · 0.19 / 1.64 | 0.10 / 0.14 · 0.10 / 0.13 | 0.08 / 0.11 · 0.08 / 0.12 |
| edit publish K = 4 | 0.07 / 1.19 · 0.07 / 1.15 | 0.89 / 2.73 · 1.55 / 2.23 | 1.71 / 2.23 · 1.86 / 2.39 | 0.15 / 0.45 · 0.14 / 0.39 | 0.19 / 9.41 · 0.12 / 0.96 |
| edit publish K = 12 | 0.11 / 1.18 · 0.11 / 1.62 | 0.75 / 5.73 · 0.66 / 8.11 | 0.86 / 10.1 · 0.65 / 6.36 | 0.13 / 1.19 · 0.14 / 0.32 | 0.12 / 26.2 · 0.12 / 27.4 |
| edit build, store total K = 1 (open+lookups+publish+close) | 2.02 / 2.37 · 2.17 / 2.48 | 4.98 / 5.75 · 5.09 / 5.80 | 4.99 / 8.60 · 5.06 / 7.08 | 2.27 / 3.17 · 2.31 / 3.00 | 7.94 / 13.1 · 4.96 / 5.56 |
| edit build, store total K = 4 | 1.77 / 3.63 · 1.91 / 2.81 | 5.61 / 8.42 · 5.70 / 7.18 | 5.68 / 6.99 · 6.44 / 7.28 | 2.37 / 2.77 · 2.44 / 3.07 | 7.88 / 12.8 · 2.75 / 5.42 |
| edit build, store total K = 12 | 2.70 / 4.13 · 2.76 / 5.54 | 8.31 / 13.6 · 8.26 / 16.3 | 14.6 / 31.6 · 8.22 / 15.5 | 3.34 / 7.05 · 3.25 / 7.55 | 3.48 / 30.4 · 3.50 / 31.1 |
| written per edit build K = 1 (KiB, median / mean / max) | 1.0 / 1.8 / 8.7 · 1.0 / 1.8 / 8.7 | 24.1 / 24.6 / 36.2 · 24.1 / 24.6 / 36.2 | 80.1 / 100.7 / 384.1 · 80.1 / 100.7 / 384.1 | 52.1 / 51.6 / 72.1 · 52.1 / 50.8 / 72.1 | 48.2 / 51.8 / 76.2 · 48.2 / 52.7 / 76.2 |
| written per edit build K = 4 | 1.2 / 2.3 / 14.7 · 1.2 / 2.3 / 14.7 | 36.2 / 56.5 / 1260.1 · 38.2 / 57.6 / 776.1 | 120.1 / 139.5 / 896.1 · 112.1 / 140.5 / 1040.1 | 58.1 / 58.7 / 88.1 · 60.1 / 58.6 / 84.1 | 56.2 / 60.0 / 88.2 · 62.2 / 62.2 / 92.2 |
| written per edit build K = 12 | 1.4 / 2.4 / 14.7 · 1.4 / 2.4 / 14.7 | 32.2 / 42.0 / 948.2 · 28.2 / 44.1 / 1368.1 | 96.1 / 120.4 / 784.1 · 96.1 / 115.8 / 896.1 | 60.1 / 59.7 / 88.1 · 64.1 / 63.7 / 96.1 | 64.2 / 62.3 / 96.2 · 60.2 / 59.6 / 88.2 |
| lock waits K = 12 (count / ms, all builds) | 36 / 209 · 48 / 7168 | 2952 / 754 · 3101 / 800 | 3021 / 826 · 2554 / 658 | 47 / 574 · 42 / 621 | 58 / 1891 · 67 / 1449 |
| syscalls per edit build (whole process) | 170 · 170 | 384 · 384 | 268 · 268 | 152 · 152 | 239 · 239 |
| disk after the fill (MiB, apparent) | 246 · 246 | 318 · 317 | 312 · 311 | 550 · 550 | 544 · 544 |
| disk after the fill (MiB, allocated) | 246 · 246 | 318 · 317 | 312 · 311 | 550 · 550 | 544 · 544 |
| publish per entry, first budget of the fill (µs) | 20.8 · 28.3 | 100.2 · 95.5 | 123.2 · 117.0 | 34.8 · 35.8 | 214.0 · 246.9 |
| publish per entry, last budget of the fill (µs) | 19.6 · 24.1 | 146.3 · 147.0 | 178.7 · 179.0 | 56.8 · 53.5 | 342.2 · 347.3 |
| longest fill batch (ms) | 116.8 · 119.9 | 1139.5 · 1087.5 | 3552.4 · 2210.0 | 152.4 · 183.5 | 730.0 · 1901.6 |
| wrong reads | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 |
| errors | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 |
| crashed or failed processes | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 | 0 · 0 |

All kstash cold builds missed all 5,000 keys. Median time awaiting the lock, including rechecks, was 3.12 · 3.64 ms at K = 4 and 12.01 · 11.64 ms at K = 12. **The slowest K = 12 cold publish spent 658 of 666 ms waiting** (run 2; in the earlier session, 73 of 82 ms). Four cold builds and seven first edits waited over 600 ms each. A different cold publish took 659 ms with only 16 ms waiting. That split is consistent with a slow first segment roll (below), but the gate didn't time individual syncs. We didn't reproduce the 658 ms wait or establish its cause. Waits and p95 are diagnostics, not part of the median bar.

### Where the time went

**K = 12 lock tail.** At the default budget the eighth cold writer rolls the segment. The first appends 5,509,264 bytes; each later one adds 432,424 (400 private keys). Seven fit in 8 MiB, eight don't. A stall then can block four more cold writers and the seven earlier writers' first edits. Creation does no syncs. With no intervening rebuild, the first roll syncs `index.1` under the writer lock to make its size durable before renaming the new manifest (`DESIGN.md` §9 I10, §§10.3–10.4, §§10.6–10.7).

Separate from the gate: 500 fresh stores, K = 12, each worktree running a cold build then one edit in fresh processes. We timed `flock` and `fsync` alongside `kstash_stats`. Per cold publish, median / p99 / max: 12.24 / 33.23 / 52.63 ms waiting, 1.80 / 7.16 / 13.67 ms holding the lock, 10 / 29 / 35 lock attempts. Every store rolled once; none rebuilt.

A separate trace showed the same split: four cold builds and seven first edits waited behind the eighth cold writer. It held the lock for 76.43 ms, 72.66 ms in `fsync(index.1)` alone. The process that waited longest made 90 attempts; other writers held the lock for 100.96 of its 102.37 ms wait. Queueing instead of polling can't shorten a writer's sync. A 102 ms btrfs transaction commit coincided with the trace; the next host check also detected unrelated tests.

**Cold publish.** Separate from the gate: alternate two release executables on fresh stores, reversing order on each pair. 30 pairs at K = 1, 12 at K = 4, 10 at K = 12. Each worktree runs as a fresh process. Median ms per process, including contention. Each row compares just that change against the preceding implementation; the last pairs both endpoints directly. Compare within rows: in particular, sync time varies between sessions.

| change | K = 1 | K = 4 | K = 12 |
|---|---:|---:|---:|
| defer creation barriers | 20.01 → 9.46 | 21.72 → 16.67 | 39.77 → 35.47 |
| discard verified hits while waiting | 9.51 → 9.54 | 16.86 → 14.22 | 35.62 → 26.89 |
| smaller first index, grow to the rebuild floor | 9.54 → 5.99 | 14.55 → 10.36 | 26.79 → 20.01 |
| reserve batch metadata, skip probes without an index | 5.76 → 5.44 | 10.48 → 10.26 | 20.97 → 19.40 |
| all four | 14.92 → 5.81 | 23.73 → 10.39 | 41.88 → 19.51 |

- Creation has no earlier work to protect. Keep the atomic manifest rename; drop all four syncs. The first roll syncs the initial index before switching manifests, unless a rebuild has replaced and synced it already. Power loss before that switch can lose the whole epoch (`DESIGN.md` §11). At K = 1 `strace -c` now sees three `pwrite64` calls (manifest, segment, index), down from 433, and no `fsync`.
- Waiters can verify shared records in parallel. After each busy 3 ms interval they refresh as readers and compact the batch; only surviving keys need the locked recheck. A fully redundant batch needs no lock if there are no promotions. These worktrees have private keys, so they generally still need it. Median K = 12 time awaiting the lock, **including** these checks: 30.81 → 11.60 ms across all four changes.
- One sequential 8 MiB image instead of merged slot writes wasn't worth it. At K = 1 it took 9.19 vs 9.37 ms and wrote 13.90 vs 11.38 MB including records; at K = 4 and 12 it took 18.84 and 31.47 vs 14.39 and 27.04 ms. With 1 MiB of slots the same merge rule already gives a single index write and just 6.56 MB in total. On later writers, closer slots mean more gap bytes copied but fewer calls (K = 12 median 573 → 925 kB, 331 → 84 writes). Bigger initial batches can start larger.
- Simply lowering the rebuild floor to 1 MiB took four rebuilds (2, 4, 8, 16 MiB) in the 4.7-budget fill. One scattered trial starting at 4 MiB and growing at ¾ occupancy failed the all-hit check (the experimental script didn't distinguish a miss from an error or wrong hit); two repeat trials passed. Instead, grow the small table at ½ occupancy directly to the existing budget-based floor. Keep the ¼-size shrink threshold. In two opposite-order pairs against an 8 MiB start, scattered lookups were 5.57 · 5.60 vs 5.62 · 5.56 ms, with no misses. Longest fill batches were 83 · 99 vs 82 · 96 ms. First-budget µs/entry: 20.9 · 20.3 vs 18.8 · 20.6; last: 23.6 · 22.2 vs 20.8 · 23.8. The extra rebuild costs writes: two rebuilds (8 + 16 MiB of slots) vs one (16 MiB), ~1,618 vs ~1,587 MiB total across the fillers (sampled `wchar`). A separate trace of `pwrite` between index growth and sync confirmed the rebuild byte counts.
- Before locking at K = 1, temporary monotonic timers around each part of record preparation (40 fresh processes, medians, timer overhead included) measured 4.33 ms: 2.49 appending header, key, value and padding to the batch, 0.97 computing both checks, 0.30 fingerprinting and deduplicating, 0.30 growing the record list, 0.15 probing the absent index. Reserving the entire byte buffer barely changed serialization (2.43 ms), and would allocate for duplicates and rejected values. Reserve metadata instead. The gate binary has no added instrumentation.

**Lookups.** Open is timed separately. It includes mapping the index (LMDB: data file); kstash maps the first segment on demand during lookup. The following measurements are separate from the gate. Fresh release processes, 1 MiB of slots, default builds. For each backend, 200 small all-hit builds and 200 / 400 / 720 edit builds at K = 1 / 4 / 12. At K ≤ 4 the processes shared a set of K CPUs; at 12 all hardware threads were available. Timed as in the gate, with `getrusage` around each window. Only samples from `perf record -k mono -e cycles:u -c 61007` inside the lookup timestamps count, not key generation, caller verification or publishing. Times and minor faults are process medians; percentages are approximate shares of sampled user cycles, **not** additive wall times. System time includes fault handling.

| workload | open µs | lookup µs | copy | mix32 | CRC32C | minor faults | system µs |
|---|---:|---:|---:|---:|---:|---:|---:|
| kstash small | 118 | 2,120 | 20% | 19% | 14% | 33 | 145 |
| LMDB small | 75 | 2,528 | 24% | — | — | 87 | 131 |
| kstash edit K = 1 | 112 | 1,830 | 19% | 21% | 16% | 34 | 115 |
| LMDB edit K = 1 | 74 | 2,628 | 23% | — | — | 89 | 89 |
| kstash edit K = 4 | 129 | 2,454 | 21% | 19% | 16% | 40 | 135 |
| LMDB edit K = 4 | 79 | 2,615 | 21% | — | — | 167 | 153 |
| kstash edit K = 12 | 144 | 3,183 | 22% | 18% | 19% | 46 | 98 |
| LMDB edit K = 12 | 94 | 3,423 | 19% | — | — | 240 | 169 |

At K = 1 the rest of kstash's edit path was mapped reads outside the copy (23%), segment lookup (11%), fingerprinting and probing (5%) and other work (5%). LMDB spent 39% in node search alone. The two checks are work LMDB doesn't do, but not all the cycles in those functions are inherent in verification. Likewise, the mapped-read percentage includes generated code for propagating success through a fallible interface.

**How much is code generation?** A sample at an instruction following a load can include stalls earlier in the pipeline. Rather than assigning all those cycles to the compiler, we measured three successive changes to x86-64 machine code in disposable copies of the release executable. No relinking or moving other code; same format, I/O, verification and caller's check. None of these changes is in the gate binary.

1. **Mapped results.** At the slot read and the shared header/value read site, `Mapping.read_at` returns a bool in `al`. Even though this arm cannot produce an I/O error, `bool!IoError` materialization stores the bool, padding and tag with widths 1, 1, 2, 1. For example, `mov ecx,[rbp-0x30]` spans three stores; then `movzx rax,byte [rbp-0x2c]; test rax,rax` tests the error tag, followed by another spill and reload. Jump straight from `movzx rax,al` to the existing bool test or epilogue. False is still false.
2. **Cached segment.** Same pattern for `?File!IoError` on a segment-cache hit. Forward the cached file ID and presence byte (`eax`, `cl`) directly to the output stores, not through the padded stack result. Leave uncached opens and errors alone.
3. **`mix32` loop.** `mov r8,[...]; xor lane,r8; movabs r8,0x9e3779b97f4a7c15; imul lane,r8; rol lane,31` four times per block → load the multiplier once before the loop, `xor lane,[...]; imul lane,r8; rol lane,31`. The loop test already checks carry on `i + 32` and compares it with `rest.len()`; don't repeat `i ≤ i + 32 ≤ rest.len()` inside. Same four lanes, number of rounds, tail and finalizer.

**Paired savings, µs per 5,000 lookups.** Compare each variant **against stock**, not against the previous column. Matching stores, fresh processes; shuffle the four executables for each build number. Launch K worktrees together, finish the wave before the next variant (unlike the gate's independent edit loops). Take the median within each wave, then the median of paired differences. Brackets: central 95% of 5,000 bootstrap resamples of whole 20-build store sequences. As with the profiles, CPU affinity limited runs to one CPU for small and K = 1, four for K = 4. Background load varied; one-minute load 3.0–5.7 at step ends.

| workload | paired waves | stock µs | mapped only | both result paths | both + loop |
|---|---:|---:|---:|---:|---:|
| small | 600 | 2,011 | 11.5 [8, 18] | 10 | 88 [84, 93] |
| edit K = 1 | 600 | 1,945 | 10.5 [5, 17] | 8 | 87.5 [84, 93] |
| edit K = 4 | 320 | 1,802 | 12.5 [−11, 36] | −12.8 | 67.3 [39, 109] |
| edit K = 12 | 240 | 2,060 | 44.5 [40, 50] | 55 | 156.3 [149, 162] |

The mapped-result effect is small at K = 1 and unresolved at K = 4. The segment change isn't a consistent win. Most of the combined saving came from the loop: pairing the last two variants directly gave 79.5 µs on small and 79.5 / 89.8 / 95.8 µs on edits. As a cross-check, `perf stat` over whole fresh K = 1 edit processes (80 per executable) gave median user instruction counts of 86.33M → 86.04M → 85.93M → 83.67M; LMDB 76.30M. Those counts include the harness, not just the timed windows.

**Previous losses.** In the earlier session the two losing edit medians trailed LMDB by 0.5 µs at K = 1 and 34 µs at K = 4. The measured codegen savings together exceed both gaps, even with both checks on every hit. The mapped spill alone is large enough for the former but doesn't establish the latter. These are counterfactuals on this host, not proof of the cause of a particular earlier timing difference. The library hasn't changed on Linux; the swing to a strict win illustrates session variation.

The C boundary is per window, not per key. A C loop on an open handle (11 × 1M empty `kstash_get_many` calls) took a median 34.6 ns/call **including** argument checks and the refresh clock. Even charging the whole cost as export overhead gives ~0.2 µs for six windows, not tens of µs.

**Source changes not adopted.** With other tests running, we randomized executable order for each K = 1 edit on matching stores. Reading the fixed key words directly and shifting the final partial word out of a full load made no clear difference (1 µs slower, 640 pairs). Iterating `mix32` in `chunks(32)` cost 124 µs (480 pairs). Neither justified changing the library.
