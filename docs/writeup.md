# What a compiler or shader cache needs from a store

Suppose two builds start with the same inputs and an empty cache. Both compile the same function. If both publish, one copy is enough. If neither copy reaches the cache, the next build compiles it again. But if a build reads code for a *different* function, it can silently produce a broken binary.

That distinction determines the interface. A key is a hash of everything that affects the output. Changing the compiler, target, flags or dependencies must change the key if it can change the bytes. Each key therefore names one immutable value. A reader needn't see the latest publish or a consistent snapshot across keys: **every hit must be right, and every miss must be recoverable by the caller**. A put is an opportunity to save future work, not a commitment to keep the bytes.

This is the part of a shader cache such as Mesa's that a store can address. Deciding what belongs in the key, whether an output is reusable and how to produce it on a miss stays with the application. A database that holds source data has different obligations.

## Open without walking the cache

A process that lasts one build can't afford to read a directory of keys before its first lookup. kstash opens a small manifest and maps one shared hash index. The manifest identifies the index and the live interval of numbered segment files. A handle opens segments on demand. Several processes can share the same pages without sharing a heap, registering readers or contacting a service.

A batch supplies adjacent 32-byte keys. A lookup starts at the key fingerprint's home slot and inspects at most 128 slots, even in a damaged table. Each 16-byte slot holds a fingerprint, part of a segment number, an offset and a length. These are **hints**. A reader might see half of a writer's slot update, a reused segment number or an old index. It checks the location against the current view and file bounds, compares the length and full key at the record, copies into the caller's buffer and verifies CRC32C and a separate non-linear hash over key and value. Only then does it report a hit. Neither check authenticates a writer. As with any checksum, a collision can hide damage. Recovery also assumes values aren't crafted to look like valid records.

Copying matters. The caller can keep the result while the handle drops a mapping. A writer unlinks obsolete files rather than truncating them, so another process can finish reading an old mapping. The kernel releases the file when its last reference goes away. No reader table has to survive a killed process. As with other mapped readers, external truncation or media errors can still cause `SIGBUS`.

## Publish, evict, recover

Writers prepare records in batches, then serialize changes with an exclusive `flock`. Under the lock a writer refreshes its view and checks for entries another process already published. It appends records before writing the slots that point to them. Adjacent slot updates can share a write. This is not an atomic batch: a killed writer can leave a record with no slot, or a partly updated slot. The former wastes space until eviction; the latter has to pass the same checks as every other lookup. The OS releases the lock on process exit.

At a segment boundary the writer advances the live interval to fit the budget and switches the manifest by rename. Eviction removes whole old segments. Their slots become reusable without editing every affected index page. A bounded number of hits near eviction can be copied forward at the next publish or, if the lock is free, at close. Ordinary reads never write a last-used timestamp. When dead slots accumulate, a rebuild can replace the index. It needs room for the old and new tables at once; the budget is not an instantaneous filesystem quota.

A killed process leaves the kernel's page cache intact. Power loss does not. kstash syncs metadata at segment rolls rather than making every publish durable. Don't rely on a fresh store surviving a power loss before its first roll. A surviving index entry can point into a hole or past the end of a segment. Records that can't be read and verified miss. Syncing sealed segments is optional. On a later write, a missing or wrong-sized index can be rebuilt from verified records. An invalid manifest can cost the whole cache; an I/O error reading it is not permission to wipe it. [DESIGN.md](../DESIGN.md) specifies the ordering and limits.

## Checking the contract

Test values are deterministic functions of their keys. A reader in any process can check the length and every byte without a shared log of which racing puts completed. This catches wrong hits but would also accept a store that always missed. Separate checks require new entries to hit after recovery, exercise eviction and rebuilds, and check that a small all-hit build writes nothing.

### Simulation

The store core takes a disk interface. In [simulation](../src/sim/), the filesystem implementation runs in Kova's `testing::World`. Seeded schedules interleave writers and stale readers, inject failed I/O and kill processes. A separate test kills at successive mutations of a scripted publish. Fuzz cases damage manifests, slots, records and file names, including plausible fingerprints paired with impossible locations.

A test disk journals changes and sync points. With all processes stopped it can keep different prefixes of unsynced writes for different sectors, choose surviving file sizes and roll back directory changes. This produces torn records and reordered data that `SIGKILL` alone cannot. It models a particular set of possible filesystems, not the actual mapping code or every device's persistence rules. A failing schedule can be replayed:

```sh
KSTASH_SIM_START=0 KSTASH_SIM_SEEDS=1 tools/kova test --release src/sim \
    --name='writers, stale reader, kill and power loss'
```

### Linux processes and mapped reads

[`tests/real_os.py`](../tests/real_os.py) links a C driver against the release library. One run on Linux with Kova `e3cc604db` gave **zero wrong reads, unexpected crashes or failed checks** in all four suites:

- **Crash:** Linker wrappers first record the sequence of successful write-path calls. The suite repeats each workload, killing just after each call in turn and checking the prefix. It also kills writers at random while readers and edit builds continue.
- **Corruption:** Cases range from bit flips and misplaced records to truncated files and non-regular directory entries. Truncation tests run without live mappings. Some cases produced allowed I/O errors; for example, a directory in place of the lock can prevent publishing. Safe reads do not imply that every damaged directory can be repaired automatically.
- **Race:** Writers forced segment rolls and index rebuilds while readers checked hits and an edit loop ran. Some readers kept their handles; others reopened the store.
- **Fill:** Concurrent writers published several times the budget. Space at rest stayed below each tested budget. The suite also samples usage during writes, counting a rebuild's temporary second index separately.

### Real-disk power-loss replay

At `da48bc0`, we ran the [replay script](../tests/power_loss/README.md) with seed 19 and ext4 on a loop device through Linux `dm-log-writes`. The single-writer workload covered creation, fill, index repair, a wipe and a segment roll. The log contained 808 write entries.

We replayed **192 crash states**: all 152 flush/FUA boundaries, 32 random write prefixes and 8 stage marks. We remounted each state for four verifier runs: scan the original keys, publish fresh keys, verify them and scan the original keys again. **0 wrong reads, 0 crashes, 0 failures.**

The number of surviving keys followed the [sync policy](../DESIGN.md#power-loss). No keys survived through creation and fill: creation does not sync, and the fill left segment data unsynced. Once repair synced the rebuilt index, 97 keys survived. The count fell to 0 after the wipe, then rose to 232 and 544 after the roll's syncs. In 149 of 192 states every original key was a miss, which the contract allows.

This run did not cover XFS or btrfs (selectable with `--fs`), other seeds or physical power cuts.

## Cost on the build-cache workload

The [gate table and verdict](../bench/README.md#results) compare kstash, SQLite, LMDB and libmdbx in fresh processes with a warm page cache. For an edit, read **edit build, store total** alongside **written per edit build**: a lookup-only timing misses open, writer contention, publication and close. For a shared cache, compare cold publishes with multiple processes and lookups with entries scattered across a full store. The fill rows show the cost of eviction and space on disk. These are store measurements, not end-to-end compiler or shader build times. The [backend settings](../bench/README.md#backends) matter: the stores do not promise identical durability or perform identical verification work.
