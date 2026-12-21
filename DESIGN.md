# kstash design

Format v1. This file is the spec: code, tests and this text change together. Every decision carries its why; numbers marked *prototype* come from a Zig implementation of this design, measured before the Kova one existed (Linux, NVMe, btrfs, 12 cores, warm page cache, fresh process per build).

## 1. Contract

Use a trusted local directory on one machine, never the only copy of your data. There are no snapshots. The caller must hash all inputs, including dependencies, settings, target and producer version. Verification assumes no checksum collisions and no values crafted to contain valid records that a recovery scan could mistake for entries (§8).

- **Keys** are 32 bytes, the hash of everything the value is derived from. A key names one value forever: a put for a key already present is dropped (first value wins). kstash relies on this: any record that verifies under a key is a right answer for it (I1).
- **Values** are 0 to 1,048,575 bytes, immutable. Larger ones are refused, counted in `too_large`.
- **get**: the exact bytes put for the key, or a miss. Never other bytes, whatever happened to the files.
- **put**: best effort. A put may be lost (crash, power loss, lock timeout, full disk, probe bound); a later get misses.
- **Budget** `B` bounds the disk: live segments + index + manifest ≤ `B` + one record after a roll; index growth, rebuilds and budget cuts can temporarily exceed this bound (I8).
- No deletes, overwrites, ordering, ranges or transactions; no daemon; any number of processes and handles.
- **Limit of the contract**: reads go through `mmap`, so a mapped page that can't be read (a media error) or a store file truncated by something other than kstash raises `SIGBUS` in the host. kstash never shrinks a file (I4); the rest is outside its reach short of reading with `pread`, which costs 6× (§15).

Why so narrow: derived-data caches (compiler outputs, shaders, bytecode) need exactly this, and each removed feature removes a class of states to get right (no delete → no tombstone protocol; immutable values → no torn update of a value; hash keys → no key comparison beyond equality).

## 2. Files

The caller names a directory `<path>`; format v1 lives in `<path>/v1/`, created at open with any missing parents (callers pass paths like `$XDG_CACHE_HOME/<tool>/…` that often don't exist yet). A later format uses `v2/` beside it: two library versions sharing `<path>` (an old and a new compiler) each keep their own store and budget instead of wiping each other's. Version names are `v` followed by a decimal u32 without leading zeros. The disk and the C header (`KSTASH_FORMAT_VERSION`) take the version from the manifest codec's constant.

Pass the store root as `PATH`, not its `v1/` subdirectory. `kstash list PATH` scans version directories without opening a store. It reports segment and index counts, apparent bytes in recognized files and the number of foreign entries. It neither creates a store nor locks out writes, so counts can change during a scan.

`kstash remove PATH VERSION` is for an explicitly retired version, never this build's current one. Use a trusted root with stable directory names. The tool doesn't follow symlinks, even in `PATH`. Removal refuses a symlink at the current directory or its lock, and foreign entries in the target (including hard links and a nonempty lock). It takes the target's exclusive `write.lock` without waiting, checks the entries again, unlinks data files, then removes the lock name and directory before closing the lock. Stop users of the retired version first: the lock excludes an active writer, not readers, queued writers or future opens. The tool never needs to decode a different format. It checks file names and types, not contents: use only a dedicated cache directory and don't rename directories during removal.

```sh
kova-out/release/kstash list ./cache
kova-out/release/kstash remove ./cache v2   # only if v2 is retired and all its users have stopped
```

The library only ever creates, renames or removes these names inside `v1/`:

| name | what | written | lifetime |
|---|---|---|---|
| `write.lock` | writer lock (`flock`, exclusive) | never (empty) | forever |
| `manifest` | the store's root: window, index, budget | replaced by rename of `manifest.tmp` | until replaced |
| `manifest.tmp` | next manifest | created fresh, synced except for the first manifest, renamed | |
| `index.<id>` | the hash index: slots only | created fresh by a rebuild; then slot runs by `pwrite` under the lock | until a manifest names `index.<id+1>` |
| `seg.<gen>` | append-only records | created fresh by a roll; appended under the lock | until `gen < oldest` (eviction) |

`<id>`, `<gen>`: decimal u64, no leading zeros; other spellings (overflow, sign, leading zero) aren't kstash's and are left alone. Nothing is ever truncated or rewritten in place except runs of index slots; a name is removed and created fresh (exclusive) before a new file takes it. Why: a mapped file that shrinks raises `SIGBUS` in every process mapping it; with this rule nothing that can be mapped ever shrinks.

## 3. Formats

All integers little-endian. Offsets in bytes.

### Record (in a segment, at an 8-aligned offset)

| off | size | field |
|---|---|---|
| 0 | 4 | `len`: value length, ≤ 2²⁰ − 1 |
| 4 | 4 | `gen`: low 32 bits of the segment's gen |
| 8 | 8 | `check` = `crc32c(key ‖ value)` \| `mix32(key ‖ value)` << 32 (§8) |
| 16 | 32 | key |
| 48 | `len` | value |
| 48 + `len` | 0–7 | zero padding to a multiple of 8 |

`gen` is outside `check`, so a batch is checksummed before the lock and stamped with its gen under it. A get opens the segment by the resolved gen, so `gen` can't catch aliasing (§4); it is a cheap filter for the segment scan of a rebuild, which meets records of other gens only in damaged files.

### Slot (16 bytes, in the index)

| bits | field |
|---|---|
| word 0, 64 | `fp`: fingerprint; 0 = empty |
| word 1, 63–48 | `gen16`: low 16 bits of the record's gen |
| word 1, 47–20 | `off8`: record offset / 8 (28 bits: offsets < 2 GiB) |
| word 1, 19–0 | `len`: value length |

`fp`: `h = fmix64(w0); h = fmix64(h ^ w1); h = fmix64(h ^ w2); h = fmix64(h ^ w3)` over the key's four little-endian words (`fmix64`: MurmurHash3's finaliser), 0 mapped to 1. Why chained, not the first word: keys are meant to be hashes, but a caller's structured keys must not cluster the table; chaining (not a XOR of the words) keeps permuted or repeated words apart. `home = fp & (nslots − 1)`.

### Index file

`(nslots + 128) × 16` bytes of slots, no header; `nslots` a power of two, 2¹⁰ to 2²⁴. The 128 tail slots let a probe that starts at `nslots − 1` run its full bound without wrapping. Usable only if its size is exactly that.

### Manifest (64 bytes)

| off | size | field | valid when |
|---|---|---|---|
| 0 | 8 | magic `"KSTASH\0\0"` | equal |
| 8 | 4 | format version | = 1 |
| 12 | 4 | `log2(nslots)` | 10–24 |
| 16 | 8 | `epoch`: random, set when the store is created | any |
| 24 | 8 | `oldest`: oldest live gen | ≥ 1 |
| 32 | 8 | `active`: gen being appended to | `oldest ≤ active < oldest + 2¹⁴`, `active < 2⁶³` |
| 40 | 8 | `index_id` | 1 to 2⁶³ − 1 |
| 48 | 8 | budget `B` | 1 MiB–64 GiB |
| 56 | 8 | `check` of bytes 0–55, as a record's | equal |

Anything else, or a file that isn't exactly 64 bytes, is no manifest (§10.6). The segment size `S` is derived from `B` (§7), not stored: one source for it. Why gens and ids below 2⁶³: a writer's `active + 1` and `index_id + 1` stay representable without a check at each use; a store never gets there (one roll per µs: ~290,000 years).

## 4. Generations

Segments are numbered by a 64-bit gen, from 1 per epoch. The live window is `[oldest, active]`, fewer than 2¹⁴ gens: a roll advances `oldest` to keep it so (10.4), whatever the segments' sizes (empty segments, segments shrunk by power loss). A slot stores 16 bits; it resolves to `g = oldest + ((gen16 − oldest) mod 2¹⁶)`, live only if `g ≤ active` (computed as `d = (gen16 − oldest) mod 2¹⁶`, dead if `d > active − oldest`: no sum that can wrap). A slot whose gen left the window is *dead*: inserts reuse it, readers skip it, and a reader never opens a segment outside its window (which is what makes remembering a missing segment safe).

Wraparound needs no handling: after 2¹⁶ gens a dead slot may resolve into the window again and point at an unrelated record; that record fails `len`, key or `check` (I1), so it reads as a miss. Prototype: 18.7k gens in 20 s with `S` = 1 MiB, 0 wrong reads.

## 5. Index

- **Probe**: from `home`, at most 128 slots (`MAX_PROBE`), stop at the first empty one. Readers and writers share the bound, so a garbage or full index costs at most 128 slot reads per probe (prototype: whole index random → 12M gets in 0.94 s, all misses).
- **Insert**: the first slot in the probe that is empty or dead and not taken by this batch. None within 128 → the insert is dropped (`dropped`). Slots are never emptied (only a rebuild clears them), so a reader stopping at an empty slot misses no live entry.
- **Size**: the budget-based size is the smallest power of two ≥ ⌈2 × `B` / 1 KiB⌉, clamped to [`2¹⁰`, `cap`]. `cap` is the largest power of two with `16 × nslots ≤ min(B / 8, 256 MiB)`. At creation use the smaller of the budget-based size and `max(2¹⁶, 2.5 × first batch entries)` rounded up to a power of two. This starts a default store with 5,000 entries at 1 MiB of slots instead of 8 MiB, but allows larger first batches. A rebuild targets 2.5 × live entries rounded up to a power of two and clamped to [empty-store creation size, `cap`] for the manifest's `B`. The floor leaves room for a cold batch after a repair with few survivors, without jumping straight to a budget-sized index. For example, with `B` = 1 GiB, rebuilding at 35,157 live entries gives 2¹⁷ slots (2 MiB before the tail), not 2²¹ (32 MiB). Grow to the target immediately; shrink to it only if it is at most ¼ of the current slot count or the current index exceeds `cap`. Otherwise keep the current size: halving the index can admit just enough extra segments to double it again at the next rebuild. Why small at creation: on btrfs a cold publish costs ~2–3 µs per dirtied index page; a 16 MiB index made it 37% slower (*prototype*). Why capped: a rebuild holds the whole new table in memory: `16 × (nslots + 128)` bytes, at most `min(B / 8, 256 MiB) + 2 KiB` including the tail. It also needs that much extra disk until the manifest switch is durable and the old index can be removed (I8, I9). Past the cap, small values get dropped inserts (misses), never more disk or memory. Sizes at the cap (200 B values, `B` = 2 GiB) → 2²⁴ slots, ~6.7M live entries.
- **Rebuild due** when, at the end of a publish, sampled occupancy exceeds ½ below the budget-based size or ¾ otherwise (non-empty, live or dead, share of 8 index pages of 256 slots), or the index is above the cap for the manifest's `B`. Grow smaller tables early: at ¾ full a batch can already lose inserts to the probe bound. With few dead slots, crossing ½ typically doubles the table; dead slots count toward the trigger but not the target. At the cap, occupancy triggers a rebuild only if ≥ ¼ of the sampled slots are dead: a rebuild at the same size frees only dead slots, which appear only at rolls (without this, a full index at the cap is rewritten at every publish). The pages are drawn from the batch's first `fp`: deterministic in simulation, uniform since `fp` is. Why sampling: dead slots are reused only when an insert meets them before an empty slot, so they pile up (prototype: 0.84 after 2.3 × `B` written, every miss probing far); 8 page reads find it. One trigger only: with mixed fingerprints, probe length and dropped inserts follow occupancy, and a trigger on drops alone would rebuild at the same size and drop again.
- **Rebuild**: two passes under the lock. Count live slots (count capped at `cap + 128`), size one table as above, then read again and insert directly into it. The extra read on this rare path avoids keeping a list of slots alongside the table (I2). Read the old index in 64 KiB chunks. When unusable (missing, wrong size), scan the live segments instead, newest first, in 2 MiB windows. Count only verifying records; on pass two insert up to `cap + 128` of them and count the rest as dropped. A header whose `len` is over 2²⁰ − 1 or whose value passes the EOF is no record (checked before hashing), garbage is passed 8 bytes at a time, and a segment's scan stops at its first failed `read_at` (EOF or reservation); a read error fails the rebuild. Frequency (*prototype*): one rebuild per ~4.5 × `B` written with ~1 KiB values.

## 6. Eviction and lazy promotion

- **Eviction** is FIFO by whole segment: at each roll, `oldest` advances while `sealed + S + index + 64 > B` (64: the manifest) or the window would reach 2¹⁴ gens. Cost: one manifest rename and unlinks (prototype: 0.38 ms median per roll with eviction). No per-entry work: the evicted segment's slots become dead by leaving the window.
- **Lazy promotion** keeps the working set alive under FIFO (S3-FIFO's "lazy promotion", Yang et al., SOSP 2023):
  - A hit is a candidate only near eviction: `g < active` and `(active − g) × S ≥ ¾ × (B − index)`, i.e. its segment is in the oldest quarter of a full store. A store that isn't full promotes nothing.
  - The handle remembers `(key, fp, loc)` of candidates, up to 256 or `S / 8` bytes of records; past that, nothing more.
  - At the handle's next `put_many`, in the same lock hold, after its own records: for each candidate, check that a slot still holds exactly `(fp, loc)` and that `g` is still in the window and still a candidate; then read and verify the record, append a copy, take that slot for this batch (so no insert of the batch picks it), and rewrite it to the new location. Any check fails → skip.
  - At `close`, pending promotions are published if the lock is free at once; otherwise dropped.
  - Why not on every hit: a get never writes or waits. Why near eviction only: an entry is copied at most once per ~¾ of the budget written, and a small store's all-hit builds write nothing (the gate allows a mean ≤ 4 KiB per edit build, §16.6).

## 7. Limits

| | value | why |
|---|---|---|
| key | 32 B | hashes; fixed size keeps slots and comparisons simple |
| value | ≤ 1,048,575 B | 20-bit `len` in a slot; bigger outputs belong in files |
| budget `B` | 1 MiB–64 GiB, default 256 MiB | above, the index cap (§5) limits entries, not disk |
| segment `S` | `clamp(pow2 ≤ B / 32, 64 KiB, 64 MiB)`, not an option | eviction granularity ~3% of `B` |
| segment reservation | `S` + 1 MiB + 48 B; the kernel rounds a mapping of it to whole pages, reads stay within it | a segment ends at most one record past `S` |
| index | slots: 16 × `nslots` ≤ min(`B` / 8, 256 MiB), + 2 KiB of tail slots | §5 |
| processes, handles | any; one writer at a time | |

A writer whose options give another `B` than the manifest's writes the new `B` at its next roll. `S` follows: a smaller `S` takes effect at the roll after the current segment reaches the old `S`. A handle maps a segment with the reservation of the `S` it knew when it opened it; records past that (the active segment after `B` grew) are misses for that handle until it reopens the segment after it left the window. Reads are bounded by each file's EOF and the reservation, so neither change risks more than misses.

Mappings start at offset zero. `mmap` and `munmap` take the same byte length, not necessarily page-aligned; rounding by the kernel (including to 16 KiB on Apple silicon) never extends the read limit. The 4 KiB index sampling units (§5) are independent of the OS page size.

## 8. Checksum

`check` low 32 = CRC32C (Castagnoli) of `key ‖ value`; high 32 = `mix32(key ‖ value)`, a non-linear hash. A hit also needs `len` and all 32 key bytes equal (§10.2).

Why two: after power loss a record can be torn at a sector boundary (header and key kept, value tail lost); CRC32C alone accepts a random tear with probability 2⁻³²; with an independent second 32 bits, ~2⁻⁶⁴. The threat is accidental damage, not an attacker (one who can write the files can write any value): no cryptographic hash (SHA-256: +2.5 ms per 5 MB). CRC32 (IEEE) as the second half was rejected: linear like CRC32C, and +9 ms per 5 MB in software.

`mix32(m)`, `m` = key ‖ value, `n = |m|`, read as little-endian u64 words with the last one zero-padded:

```
P1 = 0x9e3779b97f4a7c15   P2 = 0xc2b2ae3d27d4eb4f   P3 = 0x165667b19e3779f9
a, b, c, d = P1, P2, P1 ^ P2, P3
each full 32-byte block (w0, w1, w2, w3):  x = rotl((x ^ wi) * P1, 31) for (x, wi) in (a,w0) (b,w1) (c,w2) (d,w3)
each remaining word w:                      a = rotl((a ^ w) * P1, 31)
h = rotl(a, 1) + rotl(b, 7) + rotl(c, 12) + rotl(d, 18) + n
h = (h ^ h >> 33) * P2;  h = (h ^ h >> 29) * P1;  h = h ^ h >> 32
mix32 = low 32 bits of h        (all arithmetic mod 2⁶⁴)
```

A full block is 32 bytes of `m` itself, the key being the first: the zero-padded last word never completes one and is always a remaining word (`n` = 40: one block, then one word; `n` = 60: one block, then words of 8, 8, 8 and 4 bytes).

Four independent lanes so the multiplies overlap; the rotate carries high bits back down, so a flipped bit spreads both ways (a multiply alone only carries upward, and two flips of bit 63 would cancel).

Cost for 5,000 hits per build (32-byte keys, 1 KiB values), Kova `e3cc604db` `--release` on a Ryzen 5 8600G. `mix32` fits its budget of 0.3 ms per 5 MB:

| | per 5 MB |
|---|---|
| `mix32`, words read with `u64.from_little_endian` | 0.28–0.29 ms |
| std `checksum::Crc32c` (hardware CRC32C) | 0.24–0.25 ms |

Verification puts both last: `len` and key compares reject almost every non-hit first. The bench gate (§16.6) measures what ships.

Assumption: values are not crafted to contain record images. A segment scan (recovery rebuild, §5) that resyncs inside a value could index such an image; the threat model above excludes it.

## 9. Invariants

Each is checked by a test (§16): the simulation asserts them after every operation or at quiescence, the fuzzers on garbage.

- **I1 Verified means right.** A get returns bytes only from a record of a live gen whose `len` equals the slot's, whose key equals the asked key, and whose `check` matches. Given the contract (§1), those bytes are the value put for the key.
- **I2 No panic on disk bytes.** Lengths, offsets, gens, sizes and directory names from disk are checked before use; arithmetic on them wraps, saturates or is checked; anything that doesn't verify is a miss. No file content makes a call panic or loop past its bounds. Besides the batch, one value of scratch and a dense put's index copy (§10.3 step 4: only with at least one surviving record per 256 slots, so at most 4 KiB per record plus 2 KiB), rebuild buffers hold at most `min(B / 8, 256 MiB) + 2 KiB` of table plus 64 KiB (index) or 2 MiB (segments) of scan space (§5). These are buffer payloads, not allocator overhead, mappings, handle caches or directory listings.
- **I3 Bounded probe.** No probe reads more than 128 slots; no writer places a slot more than 127 beyond its home.
- **I4 Nothing mapped shrinks.** No store file is truncated or rewritten except index slot runs; a name is removed and created fresh before reuse.
- **I5 One writer.** Every change inside `v1/` happens under the writer lock, except creating the directory and `write.lock` (both idempotent; losing either loses an empty store, nothing else).
- **I6 One view per hold.** Every change in a lock hold is computed from the manifest read (or written) in that hold. The sweep's safety rests on it: no other process creates or names files meanwhile.
- **I7 Records before slots.** Within a publish, a record's bytes are written before any slot pointing at them.
- **I8 Budget.** After a roll: live segments + index + manifest ≤ `B` + one record. Between rolls, add any net growth of the index since the roll (at most `16 × max(0, cap − nslots at roll)` bytes). A budget cut can leave an index larger than the new budget until the mandatory rebuild (§5). During a rebuild the old index stays until the switch is durable (I9): on top of the pre-rebuild total allow one new index (≤ `min(B / 8, 256 MiB) + 2 KiB`, §5) and 64 bytes for `manifest.tmp`, even when rebuilding at the same size. Not counted: orphans awaiting a sweep (I11) and unlinked files still mapped by a handle (until its next refresh, §12).
- **I9 Window before unlink.** A segment is unlinked only after a manifest with `oldest` past it is durable (the directory synced); an index only after one naming its successor is.
- **I10 Every manifest written is valid** (§3). Before each roll or rebuild renames its manifest, the new manifest's bytes, the index at the size it names and the directory entries it needs are durable (not later slot writes or segment data, §11). Only the epoch's first rename (`active = index_id = 1`) needs no syncs. The first roll syncs `index.1` if still named; a rebuild syncs its replacement instead. The initial manifest itself never needs to become durable.
- **I11 Sweep.** After a roll, `v1/` holds `seg.<g>` only for `g` in the window, `index.<index_id>`, `manifest`, `write.lock`, and names that aren't kstash's: orphans of crashed rolls, evictions and rebuilds are gone.
- **I12 Copy out.** No API returns a pointer or view into a mapping; values are copied into caller buffers.
- **I13 In bounds.** No access touches a mapped byte at or past the EOF the disk last observed for that file, or past the mapping's reservation.
- **I14 Epoch-scoped caches.** Observing a new epoch drops the cached index, segments, active segment's write handle and promotion candidates. A reader can read epoch A's manifest, race a wipe and open an index or segment recreated under the same name for epoch B. Until refresh this can cause misses, never wrong bytes (I1).
- **I15 One index per merged write.** Under the lock, all slot reads and writes use the same `open_write` handle on the `index.<id>` the hold's manifest names.
- **I16 Progress.** With no crash, fault, concurrent writer or budget change: a value put (not too large, not dropped) is a hit for every handle after its next view refresh, until its segment is evicted; open costs O(1) disk calls whatever the store's size.

## 10. Protocols

A *handle* holds stats and epoch-scoped caches (I14): a view (manifest copy, index handle, segment handles by gen), the active segment's write handle and pending promotions. Readers take no lock. EOFs are the disk's business: `read_at` refreshes a file's EOF once when a read passes it (§15), so the core keeps no EOF cache.

### 10.1 Open

1. The disk creates `<path>/v1/` and any missing parents (its constructor). Opening writes nothing else and never needs write access.
2. Read `manifest`; valid → open `index.<index_id>`, use it only if its size is exactly right (a writer may have replaced it between the two reads: retry the pair up to 3 times). Otherwise the view is empty: every get misses until a writer creates the store. Prototype: 30–70 µs.

### 10.2 get_many

1. If the view is ≥ 50 ms old, re-read the manifest (10.1 step 2). A new `epoch` drops the view (I14); a new `index_id` switches the index. Then unmap and close what left the view: segments with `g < oldest`, a replaced index, everything of an older epoch. Why only here: values are copied out (I12) and a handle is used by one thread at a time, so between calls no view of a mapping exists; unmapping keeps a long-lived handle from pinning evicted files, file descriptors and mappings (prototype readers held 520–580 at once).
2. Per key: `fp`, probe (§5). For a slot with equal `fp` whose gen is live and whose `len` fits the rest of `out`:
   1. Open `seg.<g>` once per handle. Not found → remembered as a miss if `g < active` (safe: the reader never opens a gen outside its window, §4). A missing active segment is not remembered: a writer recreates it (10.3 step 3), and remembering it would hide its records until it left the window. Any other error → miss, not remembered.
   2. Read the 48-byte header; compare `len`, key. Read the value straight into the caller's buffer; compute `check` over key ‖ value. All equal → hit; else next slot (a key can have a stale slot and a promoted one). A candidate whose `len` doesn't fit stops the batch before that key.
3. Misses and every failed read count as misses; nothing in a get returns an error but bad arguments.
4. A hit near eviction → promotion candidate (§6).

### 10.3 put_many

Without the lock:
1. Check arguments; drop values over the limit, duplicate keys in the batch, and keys that already hit (with any length: the first value wins, §1; these lookups count in no stat and promote nothing).
2. Reserve one buffer for the surviving records and serialise them in input order, `gen` left 0, `check` computed. Why outside: the lock is held ~2.6 ms per 5,000 cold records by every later writer at K = 12 (prototype); checksumming 5 MB inside it would add ~1 ms each.

If no records or pending promotions remain, return without the lock. Otherwise try for the lock in slices of at most 3 ms. After each busy slice, refresh as a reader and recheck without the lock: discard verified hits, compact the batch, and return if nothing remains. This lets concurrent publishers verify shared keys in parallel. One `lock_timeout` (default 1 s, zero still tries once) covers all attempts including rechecks. Even the last busy slice gets a recheck, which can finish past the deadline; then no further lock attempt, `KSTASH_ERR_BUSY` if work remains. `lock_wait_ns` includes these rechecks. `FsDisk` tries once without waiting to avoid starting a helper thread for an uncontended lock. If busy, it passes the rest of the slice to `fs::Lock.open`. In a C library Kova retries on the same file descriptor, requesting sleeps of at most 1 ms between attempts. The deadline bounds the requested wait, not time lost to scheduling or a stalled filesystem call.

Under the lock:

3. Refresh: re-read the manifest. Not found, or content invalid → create (10.6). A read error → the put fails (`KSTASH_ERR_IO`); never a wipe on an error. Open `index.<index_id>` with `open_write`, every publish (the handle's read view may hold a file removed or damaged since); not found or wrong size → rebuild from segments (§5); a read error → the put fails. Open `seg.<active>` with `open_write` (not found → `create` it); `end` = its size rounded up to 8 (skips a torn tail).
4. Recheck each remaining key against the fresh view unless this hold just wiped the store (a rebuilt index is rechecked); drop those present; compact the buffer in place. Dense batch (at least one key per 256 slots): keep a private copy of the index including the probe tail, read once in up to 64 KiB chunks through step 3's `open_write` handle (I15), or all zeros after a wipe. Use it for the recheck and insert probes with the same bound and verification. This trades at most 4 KiB per input key plus the 2 KiB tail for avoiding repeated `pread`s. Discard the copy if a roll wipes the store (§10.4).
5. Append in chunks: if `end ≥ S`, roll once (10.4). If no record can start below `S` even then, fail the put (`KSTASH_ERR_IO`) rather than retry an empty chunk. Stamp `gen` on the records starting below `S` and write that chunk at `end`.
6. Append promotions (§6) and reserve their slots before choosing slots for new records (§5): a roll during the append can make a promoted slot look dead. If a roll wipes the store (§10.4), the remembered slots belong to the old index: promotions get none.
7. Publish slots through the same `open_write` handle (I15). In a dense batch install the live slots in the private copy as they are chosen, reserving them for subsequent probes. Write consecutive changed 4 KiB pages together, stopping at the index length. Without a copy, track taken positions and write slots sorted by position; slots ≤ 4 KiB apart merge into one write of the current index bytes with the new slots applied. Only gaps need reading. On the index a wipe in this hold created (never a rebuilt one), gaps and free slots are known zeros, so neither is read; the batch still reserves each slot it takes. Why merge: on btrfs each write call and each dirtied page cost ~2–3 µs; 5,000 separate slot writes took 15 ms, merged 8.4 ms (prototype).
8. Roll if `end ≥ S`; then rebuild if due (§5): after the roll, so slots its eviction just made dead aren't copied. Unlock.

Edit build (prototype, K = 12): publish 45 µs median, ~1.3 KiB written; cold build 5,000 records: 12.7 ms at K = 1, 29.2 ms at K = 12 (mostly lock wait). A disk error mid-publish fails the put; what was written stays as dead bytes or unverifiable slots (misses).

### 10.4 Roll

0. If `active + 1` would reach 2⁶³ (only a crafted manifest gets there), wipe (10.6) instead: no valid manifest follows it (I10).
1. If `active = index_id = 1`, sync the initial index: a directory sync alone would persist its name but not its size. A rebuild before this roll has already synced its replacement. If `sync_seal`, sync the active segment.
2. Remove any `seg.<active+1>`, create it fresh.
3. Sum the live segments' sizes (saturating).
4. `oldest'` = advance `oldest` while `sealed + S + index + 64 > B` (64: the manifest) or `active + 1 − oldest' ≥ 2¹⁴`.
5. Write the manifest with `oldest'`, `active + 1`, the writer's `B` (10.7).
6. Sweep: list `v1/`; remove `seg.<g>` outside `[oldest', active+1]` (the evicted ones and orphans), `index.<id>` other than `index_id`, `manifest.tmp`. Only now: the manifest that drops them is durable (I9). Switch to the new segment.

### 10.5 Rebuild

0. If `index_id + 1` would reach 2⁶³, wipe (10.6) instead (I10).
1. Build the table in memory (§5).
2. Remove any `index.<id+1>`; create it fresh; grow it to size; write the non-zero pages; sync it. No manifest names it yet, so no reader opens it; no temporary name needed.
3. Write the manifest with `index_id + 1`, `nslots` (10.7).
4. Remove `index.<id>`; map the new one.

### 10.6 Create and wipe

Under the writer lock, if the manifest is missing or invalid (garbage, another format version inside `v1/`), not a regular file, or has no valid successor (§10.4–10.5): remove `manifest` explicitly, then all kstash files returned by `list` (§15; never `write.lock`). Create `index.1`, grow it to size, write the first manifest (10.7) with a fresh `epoch`, `oldest = active = 1`. Draw `epoch` once from `io` (seeded in simulation); if zero or the last epoch seen by the handle, use the last epoch's successor, wrapping to 1. No syncs: there is no earlier work in this epoch to protect and starting empty is always correct.

Why remove `manifest` by name: `list` skips non-regular files and a rename cannot replace a directory. For an index, segment or `manifest.tmp`, `create` already removes any leftover at the name it needs. These removals clear links, FIFOs and empty directories but never descend into a directory: a non-empty one fails the put.

### 10.7 Manifest write

Create `manifest.tmp` fresh; write 64 bytes. For the epoch's first manifest, rename to `manifest` and stop. Otherwise sync it; sync the directory (persist the names: I10); rename to `manifest`; sync the directory (make the switch durable before anything is unlinked: I9). Unlike a wipe, rolls and rebuilds never unlink `manifest` first: readers see the old or the new manifest, never a gap or a mix (rename is atomic). An invalid manifest (§3) is never written: the write fails instead (I10).

## 11. Crash and race safety

Every read verifies (I1), so no ordering below is needed to avoid wrong data; orderings exist so that finished work stays visible (as hits) and so that the root survives.

| writer state when a reader looks, or when it is killed | reader sees | next writer does |
|---|---|---|
| records partly written (10.3 step 5) | slots not yet there: miss | appends after the torn tail (`end` rounded up) |
| records written, some slots written (step 7) | hits for written slots, misses for the rest | records without slots stay as dead bytes until eviction |
| slot write torn mid-16 bytes | `fp` or `loc` garbage → verify fails → miss | — |
| promotion copy appended, slot not rewritten | the old copy: hit | the copy stays as dead bytes |
| new segment created, manifest not switched (10.4 2–5) | old window: nothing points into it | sweep removes it (`g > active`) |
| manifest switched, evicted segments not unlinked | stale readers: hits from them (still whole) | sweep removes them |
| `index.<id+1>` created, manifest not switched | old index | the next rebuild removes and recreates it; else the sweep removes it |
| manifest switched, old index not removed | stale index until refresh: misses for newer entries | sweep removes it |
| wiped and recreated (epoch changes) | its old view until refresh; records still verify (I1) | — |
| power lost before the first durable switch: manifest absent, short or corrupt | misses | wipe and create |
| same, first manifest survives but index missing or short | misses | rebuild from surviving segments |
| same, index right size but slots or records lost | verified hits or misses | append, recreating a missing active segment |
| wipe lost: old manifest or files resurface, possibly mixed with new files | only verified records hit, even across epochs (I1) | use the surviving valid root, repairing as above; sweep orphans at roll |

- `kill -9` leaves the page cache, so a killed writer's completed writes stay; the kernel releases its `flock`. A write cut short by the kill is a torn record or slot run: misses. Prototype: 49 kills (31 random, 15 at each write-path point, 3 in rebuilds) under 2,489 edit builds and a verifying reader (12.9M gets): 0 wrong; verify after: 12M gets, 0 wrong; orphans swept.
- Readers never block writers and hold no shared state: no reader table, nothing a dead reader leaves behind.
- A reader's mappings of unlinked files stay valid (POSIX); it never touches bytes past the EOF it checked (I13), and nothing mapped shrinks (I4), so kstash causes no `SIGBUS`. Prototype: 25M racing gets over 18.7k gens and 280 rebuilds, 0 wrong, no `SIGBUS`.

### Power loss

Creation and wipe do not sync (I10). Until the first roll or rebuild completes, the entire epoch can be lost (table above). Even after the directory sync before the first switch, the initial manifest's **name** can be stable but its bytes lost. Between the first switch's rename and its final directory sync, either that initial root or the fully synced successor may survive. A right-sized index is never proof of a hit: even a stale slot must lead to a record that verifies (§10.2).

After a durable switch and until a wipe, unsynced segment data and slot writes (on Linux, typically the last ~30 s of puts) and directory changes since that switch can still be lost:

- Manifest: the last durable one or a newer one renamed into place (power lost between rename and the sync after it): both whole and valid (I10).
- Index named by it: durable, right size (I10); later slot writes may be lost or point at lost record bytes → misses.
- Segments: may be shorter or have zero-filled holes; a record torn at a sector boundary fails `check` (§8).
- Segments created since the last switch may vanish (the writer recreates `seg.<active>`); unlinks after a switch may be undone (the sweep removes them again).

Cost: 3 syncs per roll (+1 for the initial index on its first roll, +1 with `sync_seal`), 4 per rebuild, roughly one roll per `S` bytes written; none otherwise. Why not sync data: a lost entry is a miss, and syncing 8 MiB per roll would cost ~10–50 ms inside the lock. `sync_seal` is for users who want a warm cache after power loss. On macOS/APFS both file and directory syncs use `F_FULLFSYNC` through `std::fs` (§17).

## 12. Concurrency within a process

- A handle is used by one thread at a time; it may move between threads (`std::AnyThread`). Many handles, in one process or many, on one directory: each takes the `flock` on its own open of `write.lock`, so they exclude each other like processes.
- A mapping is unmapped whenever the core closes its file, which is safe at any time: no view of a mapping outlives a `read_at` (§15). The core closes a file once it left the handle's view (10.2 step 1, a writer's roll or rebuild); so a long-lived handle pins evicted files for at most one refresh interval.
- After `fork`, the child opens its own handle; using the parent's is undefined.

## 13. Kova API

The root module `kstash` is the Kova API, and the only module other packages can import: `core` is not `public` in `kova.toml`, so its `pub` items stay inside the package. Every function but `valid` and `stats` takes `io: std::Io` last. Keys are a flat `[]u8` of 32-byte keys, as at the C boundary, so neither side converts.

```
pub const FORMAT_VERSION: u32 = 1
pub const KEY_LEN: usize = 32
pub const MISS: u32 = 0xffffffff
pub const MAX_VALUE: u32 = 1048575
pub type Options = core::Options              // { pub budget: u64 = 256 MiB, pub lock_timeout: std::Duration = 1s, pub sync_seal: bool = false }
pub fn (o: Options).valid() bool              // budget in 1 MiB–64 GiB, lock_timeout ≥ 0
pub type Stats = core::Stats                  // the fields of KstashStats (§14)
pub type ArgumentError = core::ArgumentError  // { BadLengths }
pub type PutError = core::PutError            // { BadArguments, Busy, Io { cause: std::IoError } }
pub enum OpenError { BadPath, BadOptions, Io { cause: std::IoError } }
pub struct Store                              // no public fields
pub fn Store.open(path: String, opts: Options, io) Store!OpenError
pub fn (s: mut Store)->get_many(keys: []u8, out: mut []u8, lens: mut []u32, io) usize!ArgumentError
pub fn (s: mut Store)->put_many(keys: []u8, values: []u8, lens: []u32, io) !PutError
pub fn (s: Store).stats() Stats
pub fn (s: own Store).close(io)               // publishes promotions if the lock is free
```

Dropping a `Store` without `close` releases its files but publishes nothing: its pending promotions (§6) are lost.

`Store` holds the core's `Store<OsDisk>`; the core is generic over the disk (§15), so tests run the same code over `FsDisk` and simulated disks. Its `Store<D>.open(disk: own D, opts, io) Store<D>!core::OpenError` takes an opened disk; every other method has the signature above and `Store` forwards to it.

`get_many` packs values in key order into `out`, sets `lens[i]` to the length or `MISS`, and returns how many keys it answered; it stops before a key whose candidate slot's `len` doesn't fit what's left of `out`. `out.len() ≥ MAX_VALUE` guarantees progress. Bytes of `out` past the packed values are unspecified (a candidate that failed to verify may have been read there).

- `open` refuses an empty path or one holding a NUL byte (`BadPath`), and options failing `opts.valid()`: a budget outside 1 MiB–64 GiB or a negative `lock_timeout` (`BadOptions`). Both are checked before anything is created. Then the disk creates missing directories (§2); its error is `Io`. Beyond that, `open` fails on no I/O: a missing or unreadable store reads as empty (10.1).
- `put_many`: `lens.len()` = the number of keys and `Σ lens = values.len()`, else `BadArguments`. `get_many`: `lens.len()` ≥ the number of keys, else `BadLengths`. Keys: a multiple of 32 bytes in both.
- Stats count a roll, rebuild or wipe once its manifest is written, even if a later step of it fails.

## 14. C API

`kstash.h` as `kova build` writes it from the root module's `export fn`s, comments aside (library `libkstash`, prefix `kstash_`; the generated header includes `<stdint.h>`, `<stddef.h>`, `<stdbool.h>`). Each export takes `io` in Kova; the header has no `io` parameter: C's call gets the real one. The exports wrap the Kova API (§13); beyond refusing unknown flags, they only translate: `KstashOptions` to `Options`, `Stats` to `KstashStats`, errors to status codes; `Kstash` is a handle holding a `Store`.

```c
#define KSTASH_FORMAT_VERSION UINT32_C(1)
#define KSTASH_OK            INT32_C(0)
#define KSTASH_ERR_ARG       (-INT32_C(1))   /* bad path, lengths or options */
#define KSTASH_ERR_IO        (-INT32_C(2))
#define KSTASH_ERR_NOSPACE   (-INT32_C(3))
#define KSTASH_ERR_PERM      (-INT32_C(4))
#define KSTASH_ERR_BUSY      (-INT32_C(5))   /* writer lock not free within lock_timeout_ms; put dropped */
#define KSTASH_MISS          UINT32_C(4294967295)
#define KSTASH_MAX_VALUE     UINT32_C(1048575)
#define KSTASH_SYNC_SEAL     UINT32_C(1)

typedef struct Kstash Kstash;
typedef struct KstashOptions {   /* zero = default */
    uint64_t budget;             /* bytes, 1 MiB–64 GiB; default 256 MiB */
    uint32_t lock_timeout_ms;    /* default 1000 */
    uint32_t flags;              /* KSTASH_SYNC_SEAL */
} KstashOptions;
typedef struct KstashStats {
    uint64_t gets, hits, misses, verify_failures;
    uint64_t written, present, too_large, dropped, promoted;
    uint64_t rolls, evicted, rebuilds, wipes;
    uint64_t lock_wait_ns, locked_ns, bytes_written;
} KstashStats;

Kstash *kstash_open(const char *path, size_t path_len, KstashOptions opts, int32_t *status); /* NULL if there is none */
int64_t kstash_get_many(Kstash *s, const uint8_t *keys, size_t keys_len, uint8_t *out, size_t out_len,
                        uint32_t *lens, size_t lens_len);
int32_t kstash_put_many(Kstash *s, const uint8_t *keys, size_t keys_len, const uint8_t *values, size_t values_len,
                        const uint32_t *lens, size_t lens_len);
void kstash_stats(const Kstash *s, KstashStats *out);
void kstash_close(Kstash *s); /* s may be NULL */
```

Open once per build and batch the keys. Use one thread at a time per handle. After `fork`, open a new handle in the child (§12). A failed open or put need not fail the build: compute the missing values as usual.

- `open` takes a nonempty path without NUL bytes (any other bytes, not only UTF-8). Unknown flags, bad budgets and bad paths (`BadPath`, `BadOptions`) give `KSTASH_ERR_ARG`, checked before anything is created. It sets `*status` to `KSTASH_OK` on success, or to the error on failure (returning NULL). For both `open` and `put_many`, `NoSpace` → `KSTASH_ERR_NOSPACE`, `PermissionDenied` → `KSTASH_ERR_PERM`, other I/O → `KSTASH_ERR_IO`.
- `open` creates missing directories (§2). Zero options select a 256 MiB budget, a 1 s writer timeout and no flags. `KSTASH_SYNC_SEAL` syncs segments when sealed, not on every put (§11).
- Both batch calls take concatenated 32-byte keys. Lengths count bytes except `lens_len`, which counts `uint32_t` elements. Invalid lengths give `KSTASH_ERR_ARG`.
- `get_many` returns the number of keys answered (§13) or `KSTASH_ERR_ARG`. The count includes misses. Supply at least one `lens` element per key. Only the answered prefix is valid: `lens[i]` is `KSTASH_MISS` or a byte length (zero is a hit). Hits are copied into `out` in key order without gaps. Ignore bytes past the sum of the hit lengths. Retry the unanswered suffix with a fresh buffer; `KSTASH_MAX_VALUE` bytes guarantee progress.
- `put_many`: `values` packed, `lens[i]` per key; `KSTASH_OK` or an error; per-item outcomes are in the stats. Pack values in key order with exactly one length per key, summing to `values_len`. Puts are best effort: `KSTASH_OK` does not mean every item was stored. Existing keys keep their values.
- `kstash_stats` reports cumulative counters for this handle, including hits, writes, oversized values and dropped inserts.
- Except for the handle passed to `kstash_close`, `s`, `status` and `kstash_stats`'s `out` must be non-NULL; a buffer with a length may be NULL only when the length is 0. Kova checks at entry, and a failed check aborts the host (`SIGABRT`). `get_many`'s `out` and `lens` must not overlap each other or the inputs: if they do, the results are unspecified, but the call still neither panics nor touches memory outside the buffers it was given.
- Batch-first: one call per batch. Memory: `open` allocates, `close` frees; the C wrapper borrows the buffers directly. The core can grow the handle's segment cache and promotion list during `get_many`.
- No pointer into a mapping crosses the API (I12).
- The ABI is versioned with the library; `KstashOptions` and `KstashStats` change only with a new major version.
- Linking: use the matching `kstash.h`. `libkstash.a` is one prelinked object, all runtime symbols local. Link it with `-lm`, or link `libkstash.so` on Linux (`libkstash.dylib` on macOS; verification status in §17). `bench/smoke.sh` checks both link modes. On Linux the runtime needs glibc 2.34 or later. The Kova compiler links a prebuilt `libkstash.a` per target, built by a pinned `kova`.

## 15. Modules

```
kova.toml             name = "kstash"
c.h                   open/fstat/mmap/munmap/close for read-only mappings
src/                  root module, the public API: Store over core::Store<OsDisk> (§13) and the C exports that wrap it (§14)
src/core/             Disk interface, formats + checksum, index, Store<D: Disk>: get, put, roll, evict, promote,
                      rebuild, wipe; no C, no OS calls
src/fsdisk/           FsDisk: Disk over std::fs (tests in testing::World; any platform)
src/osdisk/           OsDisk: FsDisk for writes, directory, lock and sync; mmap reads through c.h
src/sim/              test files only: PowerLossDisk, actor programs, the model-based simulation (§16)
cmd/kstash.c          C tool: list version directories and their sizes, remove a retired version
examples/             C example, Kova example package (path dependency on the root) and Zig binding; test.sh checks all three
tests/                real-OS suites (§16.5): `real_os.py` runs them; `driver.c`, one store process over the C API
tests/power_loss/     Linux dm-log-writes replay (§16.7), same driver
bench/                build-cache benchmark harness with a kstash backend
```

Why the split: only reads are hot. `OsDisk` maps the index and segments because `pread` costs ≥ 5 ms per 5,000 hits against 0.85 ms mapped (prototype), and std has no `mmap`. Everything else (writes, rename, remove, lock, sync) is a few calls per publish and goes through `std::fs` in both disks: one implementation, run in `testing::World` as `FsDisk`, and C only where std has no call.

### Disk interface

Every method takes `io: std::Io` last (`OsDisk` passes it to std, ignores it for mmap). Files are named by an enum (`Manifest`, `ManifestTmp`, `Index { id }`, `Segment { gen }`), never by path: the disk owns `<path>/v1/`, and a test disk can tell what each write is.

| method | contract |
|---|---|
| `open_read(name, limit) ?File!IoError` | null if not found or not a regular file (a directory, link, FIFO: foreign content, as in `list`), never an error for that. `FsDisk` checks before any open (`lstat`), so a FIFO there doesn't block it (one swapped in between the check and the open still blocks: std has no non-blocking open; a link swapped in then, or before `create`'s reopen, is followed: only a hostile local user with write access to `v1/` can do either). `OsDisk`'s mapped opens (index, segments) have no such window: `open` with `O_NONBLOCK\|O_NOFOLLOW`, then `fstat` of what it opened (`S_ISREG`); `limit`: the largest end offset the core will read (a segment's reservation, an index's size) |
| `read_at(f, off, buf: mut []u8) bool!IoError` | any open `File`; fills `buf` whole; false past `limit` for a file from `open_read` (I13); otherwise an empty read is true even past EOF on both disks, a nonempty read past EOF is false (a mapped file refreshes its EOF once first); an error when I/O fails or `f` isn't open (`NotOpen`). `OsDisk`'s mapped reads never return an error: a media error there is `SIGBUS` (§1). Copies, never a view |
| `size(f) u64!IoError` | current size |
| `open_write(name) File!IoError` | an existing regular file, for `write_at` and `read_at` (no `limit`; `pread`, never mapped); `NotFound` if missing or not a regular file (so the writer replaces it with `create`), never creates |
| `create(name) File!IoError` | removes a leftover (a file, link, FIFO or empty directory; a directory with entries is `NotEmpty`), creates fresh (exclusive), then as `open_write` |
| `write_at(f, off, bytes) !IoError` | positional: writes at `off` whatever the size, never appends; may be cut short by a kill or power loss |
| `grow(f, n) !IoError` | sparse extension; never shrinks (I4) |
| `sync(f) !IoError`, `sync_dir() !IoError` | durability points (§11); `sync_dir` is `fs::sync_dir` of `<path>/v1/` (no C) |
| `rename(from, to)`, `remove(name)`, `list() List<Name>`, each `!IoError` | atomic rename; removing a missing name is fine; `list` returns kstash's names of regular files only (a directory, link or other entry is ignored like a foreign name) |
| `lock_writer(timeout) bool!IoError`, `unlock_writer()` | exclusive writer lock on `write.lock`, created if missing |
| `close(f)` | releases the file (`OsDisk` unmaps); safe at any time since reads copy; the core closes a file once it left its view (§12) |

`read_at`'s false and its error are both a miss to a reader; a writer fails the put on an error (§10.3 step 3, rebuild) and never wipes on one, so a failing disk can't turn into a lost store. The core never constructs a `File`: it passes back what the disk returned.

`read_at` copies because the value is copied into the caller's buffer anyway: on `OsDisk` it is a copy out of the mapping, the same copy a view would need later; on `FsDisk` a `pread`. No view of a mapping exists outside `OsDisk`, which is what makes I12 hold by construction and unmapping whenever the core closes a file safe.

## 16. Tests

Oracle everywhere: each test key's value is a pure function of the key (`value(key)`), so any process checks any hit with no shared state: right bytes or a miss.

1. **Unit** (`src/core`): codecs round-trip; `mix32` and `fp` test vectors; probe and insert at the table's end; sizing and caps; window resolution across wraparound; name parsing (overflow, leading zeros).
2. **Fuzz** (I2, I3, I13): seeded garbage and mutations of manifests, slots, record headers, whole index files, segments and directory names (random, zeroed pages, `0xff` pages, real fingerprints with bogus locations, stale copies, `len` at its limits and at EOF). No panic, ≤ 128 slot reads per probe, exact bytes or a miss; new puts hit afterwards. In the eight-record test, damaging one record or its slot must spare the other seven both before and after a scan. Boundary cases cover records at and past the reservation, reported file sizes up to 2⁶⁴ − 1 and a roll that leaves no room to append. Thousands of cases per run in both builds (release keeps runtime checks).
3. **Simulation** (`src/sim`, `testing::World`): the core called directly over `FsDisk` wrapped by `PowerLossDisk`. K simulated processes (`sim.set_program` + `process::Child`) run seeded scripts of `get_many`/`put_many` over shared and private key sets, plus reader actors that never reopen (stale views); small `B` and `S` so rolls, evictions, promotions and rebuilds happen every few batches. Kills: seeded `Child.signal(Kill)` at random times, and deterministically at the n-th disk mutation of a scripted put (the wrapper disk sleeps there; the parent kills): every step of 10.3–10.7. Faults: the wrapper disk returns `NoSpace` or `Device` on the n-th call of a kind (the simulator itself never fails a call). Checks: every hit equals `value(key)` (an actor exits non-zero on a wrong read); I3–I15 at each quiescent point; I16 when no fault, kill or budget change is active; all-hit builds on a store that isn't full write 0 bytes. Run over ≥ 10,000 seeds.
4. **PowerLossDisk** (test-only, wraps `FsDisk`). Simulated processes share the disk but no memory, so its record lives on the simulated disk, in `/plj/journal`, appended only by the writer-lock holder (I5: that is every mutation; the directory and `write.lock` creations are outside it). Each journal record: `u32 kind, u32 len, u64 seq, payload, u64 check` (check as a record's, over header and payload zero-padded to 32 bytes; written last); a record cut short, failing its check or out of sequence ends the journal (a killed process's append), and the next lock holder appends after the last good one. A change's records are written before the change, and the change completes before the next record is written, so only the last good record can be undone; on taking the lock, and in `power_loss`, the disk redoes it (every kind is idempotent: write, grow, create if missing, rename if the source exists, remove if present). A change that fails after its record is written panics (the journal would no longer match the disk), except when the process is being killed (`Cancelled`): the next lock holder's redo finishes it; every later mutation of that process fails so too. `Sync` and `SyncDir` are written after the call returns: a sync cut short by a kill makes nothing durable.
   - kinds: `Begin { dir, sector }` (first: the store directory and sector size; a disk or `power_loss` for another panics), `Bind { name, file, size }` (numbers a file that predates the journal, durable at `size` bytes; written when the journal first names it), `Base { file, sector, bytes }` (the sector's bytes below EOF before its first write since the file's last sync; shorter at EOF, the rest zero), `Write { file, off, bytes }`, `Grow { file, size }`, `Sync { file }`, `Create { name, file }`, `Rename { from, to, file, replaced }`, `Remove { name, file }`, `SyncDir`. Files are numbered by the disk (inode-like). A handle opened without the lock is numbered by name at its first mutation unless a `Bind` numbers it earlier. Only a `Bind` known to follow the open can number the handle: one racing the open may name a file already replaced. Once numbered, its data follows the file across renames. If still unnumbered, the mutation panics if a record changed the name at or after the last good record seen before the open. A write to a removed file always panics. A file that a remove or a rename's replace takes away is first copied to `/plj/dead/<file>` (std has no hard link); then the wrapped disk makes the change.
   - `power_loss(seed)`, run by the parent with every process dead (it panics if `write.lock` is held): each sector with unsynced writes takes one of its versions (synced base, or after any prefix of its writes, chosen independently: reordering and tearing at sector granularity); each file one of its sizes since its last sync (the synced size, each size a write or grow set, or any sector boundary inside an extending write: writeback moves EOF a page at a time), bytes past it gone, never-kept bytes below it zero; directory changes since the last `SyncDir` keep a seeded prefix (ext4 and xfs commit metadata in order; a rename is whole or absent); dropped creates vanish with their data, dropped removes come back. The result is written over the simulated files, the journal cleared. Sector size 4 KiB, or 512 B by option.
   - Not modelled: a kill never tears a write (power loss makes the same states; real kills in 5); a fault fails its call whole (no short write, no pages dropped by a failed fsync); an fsync making its own file's name durable ahead of earlier directory changes (btrfs, ext4 `fast_commit`: 7); losing `v1/` or `write.lock`; stale blocks in place of lost data.
   - Replay every mutation prefix of creation through the first roll, including the syncs, with power loss at each. Also cut power after a wipe reuses the old names: the old root, no valid root and the new root all occur. After each power loss: the store opens, every hit is right, the next put works, I11 after its roll.
   - Gap: it runs over `FsDisk`, so a missing sync in `OsDisk` is caught only by the replay in 7.
5. **Real OS** (`tests/real_os.py`; platform coverage in §17): crash loop (random `kill -9` beside edit builds and verifying readers; replay identical puts and kill after each successful create, lock, mutation and sync, checking the libc call prefix with `tests/kill.c`: linker `--wrap` on Linux, a dyld interposing test dylib on macOS, no library hook); corruption (the modes of 2, FIFOs, sockets, links, directories); races (3 writers, 4 readers that never reopen, 4 that do, an edit-build loop; `S` = 64 and 512 KiB for many gens and rebuilds); fill past 4.7 × `B` (compare publish cost before and after `B`; check ≤ 1.1 × `B` at rest and in samples, reporting a rebuild's temporary second index separately). 0 wrong reads, no hangs or unexpected signals.
6. **Bench and gate** (`bench/`): the build-cache workload (32-byte keys, values 200 B–16 KiB, median 423 B; K = 1, 4, 12 fresh processes; small and full store) against SQLite, LMDB, libmdbx on one host in one session. Gate: better than SQLite on every column, than LMDB on lookups; disk ≤ 1.1 × `B`; mean `wchar` ≤ 4,096 B per edit build, each K and each run; max reported. `wchar` counts bytes passed to write syscalls from open through close; after publish the bench rejects writable shared data mappings, whose writes it can't count. Zero wrong reads in every suite.
7. **Power loss on a real disk** (`tests/power_loss/run.py`): Linux `dm-log-writes` under the crash suite's driver on ext4 (also xfs or btrfs). Exercise `OsDisk`'s actual syncs through creation, rolls, eviction, both rebuild paths and a wipe. Replay every logged flush/FUA boundary, stage marks and seeded random write prefixes. Mount a separate copy at each cut for filesystem recovery; scan all keys, allow any misses (even an empty store), require fresh puts to work as in 5, scan again. The complete replay must match the original unmounted device byte for byte. This tests block-write prefixes in log order, not every possible persistence order (§11).

### Running the tests

From the repository root after the [release build](README.md#build-from-source):

```sh
tools/kova test
tools/kova test --release
bench/smoke.sh            # static and shared C libraries
examples/test.sh          # C, Kova and Zig 0.17, including cross-language reads
tests/tool.py             # Python 3
tests/real_os.py          # crash, corruption, race and fill suites
```

CI (`.github/workflows/ci.yml`) runs all of these, plus `tools/kova check` with a format diff, on Linux x86-64, Linux arm64 and macOS arm64 for every push to `main` and every pull request. It builds Kova at the commit in `kova-commit`, which is the pin: change it together with `.kova`. Hosted runners have 4 KiB pages on Linux, so Linux arm64 with 16 KiB pages and the long runs in §17 stay manual.

## 17. What depends on Kova

`tools/kova build --release` ([Build from source](README.md#build-from-source)) writes the matching header, archive and shared library to `kova-out/release/`.

- Simulated kills (16.3): a killed child's `fs::Lock` must be free when `wait` returns, and its in-flight directory calls landed; the pinned Kova has the first.
- C exports (14): the pinned Kova supports `io` in an `export fn` (C passes none; Kova code passes its own). Build the C library and run tests natively. For `macos-arm64` this needs Kova on Apple silicon with Apple's command-line tools. From Linux `check --target=macos-arm64` skips `osdisk` and the exports (no macOS headers).
- `mix32` speed (§8): one load per little-endian word, bounds checks folded for constant indices.
- `fs::sync_dir`: the pinned Kova has it. Both disks call it, so a directory sync needs no `c.h`; in a simulated world it only checks the path (a change there is on the disk once made), and `PowerLossDisk` gives it its meaning in simulation.

### Platform verification

With native Kova `e3cc604db`, each configuration below passed all 177 tests in development and release, including `OsDisk` and expected panics. The release build produced the header and both libraries (§14). `bench/smoke.sh` passed with each link mode reopening the other's store. The C and Zig examples (`examples/test.sh`) and CLI tests (`tests/tool.py`) also passed.

`tests/real_os.py` ran crash, corruption, race and fill (§16.5) through the C ABI and `OsDisk`. Each row had zero wrong reads, crashes or unexpected failures.

| Platform | File system | Page size | Library revision | Runs | Kills | Verified hits |
| --- | --- | ---: | --- | ---: | ---: | ---: |
| Linux x86-64 | btrfs | 4 KiB | `cf0b3f5` | 7,662 | 616 | 100,375,309 |
| Linux arm64 (VM) | btrfs | 4 KiB | `cf0b3f5` | 12,579 | 575 | 134,694,303 |
| Linux arm64 (VM) | btrfs | 16 KiB | `cf0b3f5` | 13,659 | 575 | 144,558,460 |
| macOS 27.2 arm64 | APFS | 16 KiB | `2b3b44b` | 5,051 | 662 | 96,246,884 |

On macOS, a separate `Store<FsDisk>` trace at `f99dd7b` confirmed no sync at creation and `F_FULLFSYNC` on the files and directory specified in §11 at the first roll (with and without `sync_seal`) and index repair.

The benchmarks (§16.6) ran only on Linux x86-64. The [real-disk power-loss replay](docs/writeup.md#real-disk-power-loss-replay) (§16.7) checked 192 crash states on ext4 at `da48bc0` with no wrong reads, crashes or failures.

## 18. Decisions not taken

- **Copy-on-write B+tree over mmap (LMDB)**: ~2× disk at the same data, a reader table in shared memory whose stale slots pin pages (seen: 71 → 1,129 MiB after one stale slot), ordering and transactions nobody here uses.
- **Bitcask**: loads its key directory at open, which is the slow start Mesa's single-file cache hit.
- **SQLite**: 5.2–12.1 ms per 5,000 hits against 0.85–3.1 (prototype), WAL unbounded without a manual cap, 25–55 KiB written per edit build.
- **Zero-copy gets**: values as views into mappings forced "never unmap" (long-lived processes pinned evicted files) and still produced wrong bytes once a mapping cache unmapped (prototype bug); copying costs one copy the caller needs anyway, and makes unmapping between calls safe.
- **Wipe on another format version**: two library versions sharing a directory would wipe each other forever; a directory per version instead.
- **Backward-shift deletion at eviction** instead of rebuilds: dirties the whole index on every eviction.
- **Index sized for the smallest record up front**: 64 MiB for every 256 MiB store, mostly sparse, and slower cold publishes; rebuild-and-grow instead.
- **A sync per publish**: ~ms per publish for durability a cache doesn't need.
- **Promotion on every hit in the oldest quarter of the window**: on a store that isn't full that is every hit, ~100–256 KiB written per all-hit build.
