//! The Kova build-cache workload against kstash, SQLite, LMDB and libmdbx (README.md).
//! `build`: one process = one compiler run: open the store, look up every body's key, "compile" the misses,
//! publish them, close; every hit is checked against the bytes its key was put with.
//! `fill`: put `count` distinct entries in batches, reporting the cost per entry as the store fills.
//! Usage: bench build|fill key=value...   (keys: `Opts`)
const std = @import("std");
const Io = std.Io;
const Blake3 = std.crypto.hash.Blake3;
const linux = std.os.linux;
const kc = @import("kstash_c");

const Key = [32]u8;
const MISS: u32 = 0xFFFF_FFFF;

const Opts = struct {
    backend: []const u8 = "",
    dir: []const u8 = "",
    mib: u64 = 256, // store budget
    // build
    wt: u32 = 0, // worktree: which modules are private to it, which bodies its edits change
    build: u32 = 0, // 0: the worktree's cold build; n: its n-th edit build (edits 1..n applied)
    bodies: u32 = 5000,
    modules: u32 = 250,
    private_pct: u32 = 10, // modules whose dependency state (so keys) differs per worktree
    // fill
    count: u64 = 0, // entries this filler puts
    batch: u32 = 500, // entries per put (one transaction)
    scatter: u32 = 0, // n > 0: n fillers (wt 0..n-1) share out worktree 0's cold-build entries among theirs
    // sqlite
    page: u32 = 4096,
    mmap: u64 = 0, // mmap_size in bytes
    busyus: u32 = 0, // fixed busy sleep in µs (0: SQLite's busy_timeout schedule)
    walcap: u64 = 0, // after a commit, TRUNCATE-checkpoint once the WAL passes this many KiB (0: never)
    nockpt: bool = false, // SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE
    hitrefresh: u32 = 3600, // sqlite, lmdb, mdbx: rewrite `used` of a hit older than this (s)
    // lmdb, mdbx
    kvsync: u32 = 0, // 0: no fsync (MDB_NOSYNC, MDBX_SAFE_NOSYNC); 1: NOMETASYNC; 2: durable; 3: MDBX_UTTERLY_NOSYNC
    rdahead: bool = false, // keep the OS readahead (else MDB_NORDAHEAD, MDBX_NORDAHEAD)
    syncbytes: u64 = 0, // mdbx: MDBX_opt_sync_bytes, sync once this many bytes are unsynced (0: never)
    // kstash
    seal: bool = false, // KSTASH_SYNC_SEAL
    window: u32 = 1 << 20, // build: the caller's buffer for values, per get call (≥ the largest value)
};

fn parseOpts(args: []const [:0]const u8) Opts {
    var o: Opts = .{};
    for (args) |a| {
        const eq = std.mem.indexOfScalar(u8, a, '=') orelse fatal("not key=value: {s}", .{a});
        const k = a[0..eq];
        const v = a[eq + 1 ..];
        var known = false;
        inline for (@typeInfo(Opts).@"struct".field_names, @typeInfo(Opts).@"struct".field_types) |name, T| {
            if (std.mem.eql(u8, k, name)) {
                known = true;
                if (T == []const u8) @field(o, name) = v else if (T == bool) {
                    @field(o, name) = std.mem.eql(u8, v, "1");
                } else @field(o, name) = std.fmt.parseInt(T, v, 10) catch fatal("bad number: {s}", .{a});
            }
        }
        if (!known) fatal("unknown option: {s}", .{k});
    }
    if (o.dir.len == 0) fatal("dir= is required", .{});
    return o;
}

fn fatal(comptime fmt: []const u8, args: anytype) noreturn {
    std.debug.print("bench: " ++ fmt ++ "\n", args);
    std.process.exit(2);
}

// ---------------------------------------------------------------- workload

/// Code sizes of the bodies of a real Kova program; a value is 1.3 × code + 100 B, clamped to 200 B–16 KiB.
const code_sizes = blk: {
    @setEvalBranchQuota(100_000);
    const text = @embedFile("code-sizes.txt");
    var out: [std.mem.count(u8, text, "\n")]u32 = undefined;
    var it = std.mem.tokenizeScalar(u8, text, '\n');
    var i = 0;
    while (it.next()) |line| : (i += 1) out[i] = std.fmt.parseInt(u32, line, 10) catch unreachable;
    break :blk out;
};

fn mix(x: u64) u64 {
    var z = x +% 0x9e3779b97f4a7c15;
    z = (z ^ (z >> 30)) *% 0xbf58476d1ce4e5b9;
    z = (z ^ (z >> 27)) *% 0x94d049bb133111eb;
    return z ^ (z >> 31);
}

fn valueSize(x: u64) u32 {
    const code: u64 = code_sizes[mix(x) % code_sizes.len];
    return @intCast(std.math.clamp(code * 13 / 10 + 100, 200, 16384));
}

fn hashParts(parts: []const u64) Key {
    var h = Blake3.init(.{});
    for (parts) |p| h.update(std.mem.asBytes(&p));
    var k: Key = undefined;
    h.final(&k);
    return k;
}

/// The value put for `key`: a pure function of the key (and its length), so any process checks any hit.
fn fillValue(buf: []u8, key: *const Key) void {
    var prng = std.Random.DefaultPrng.init(std.mem.readInt(u64, key[0..8], .little));
    prng.random().bytes(buf);
}

const Body = struct { module: u32, size: u32, version: u64 };

/// A worktree's program: `bodies` function bodies in `modules` modules. A body's key hashes its module's
/// dependency state and its own text (version); private modules' dependency state differs per worktree.
const Workload = struct {
    wt: u32,
    bodies: []Body,
    deps: []Key,

    fn init(a: std.mem.Allocator, o: Opts, wt: u32) Workload {
        const bodies = a.alloc(Body, o.bodies) catch fatal("out of memory", .{});
        for (bodies, 0..) |*b, j| b.* = .{ .module = @intCast(j % o.modules), .size = valueSize(j), .version = 0 };
        const deps = a.alloc(Key, o.modules) catch fatal("out of memory", .{});
        for (deps, 0..) |*d, m| {
            const private = mix(m *% 7919 +% 17) % 100 < o.private_pct;
            d.* = hashParts(&.{ 0x5041434b, m, if (private) wt + 1 else 0 });
        }
        return .{ .wt = wt, .bodies = bodies, .deps = deps };
    }

    fn key(w: Workload, j: usize) Key {
        const text = hashParts(&.{ 0x424f4459, j, w.bodies[j].version });
        var h = Blake3.init(.{});
        h.update(&w.deps[w.bodies[j].module]);
        h.update(&text);
        var k: Key = undefined;
        h.final(&k);
        return k;
    }

    /// Edit `e` (1, 2, …): 1–3 bodies get new text.
    fn edit(w: *Workload, e: u32) void {
        const n = 1 + mix(@as(u64, w.wt) << 32 | e) % 3;
        for (0..n) |i| {
            const j = mix(@as(u64, w.wt) << 40 | @as(u64, e) << 8 | i) % w.bodies.len;
            w.bodies[j].version = (@as(u64, w.wt) + 1) << 32 | @as(u64, e + 1) << 8 | i;
        }
    }
};

// ---------------------------------------------------------------- metrics

fn nowNs() u64 {
    var ts: linux.timespec = undefined;
    _ = linux.clock_gettime(.MONOTONIC, &ts);
    return @as(u64, @intCast(ts.sec)) * std.time.ns_per_s + @as(u64, @intCast(ts.nsec));
}

fn wallSec() i64 {
    var ts: linux.timespec = undefined;
    _ = linux.clock_gettime(.REALTIME, &ts);
    return ts.sec;
}

const ProcIo = struct { wchar: u64 = 0, write_bytes: u64 = 0, syscw: u64 = 0 };

fn readProc(path: [:0]const u8, buf: []u8) []const u8 {
    const fd = linux.open(path, .{}, 0);
    if (linux.errno(fd) != .SUCCESS) fatal("can't open {s}", .{path});
    defer _ = linux.close(@intCast(fd));
    var n: usize = 0;
    while (n < buf.len) {
        const r = linux.read(@intCast(fd), buf[n..].ptr, buf.len - n);
        if (linux.errno(r) != .SUCCESS) fatal("can't read {s}", .{path});
        if (r == 0) break;
        n += r;
    }
    if (n == 0 or n == buf.len) fatal("empty or truncated {s}", .{path});
    return buf[0..n];
}

fn procIo() ProcIo {
    var buf: [1024]u8 = undefined;
    var r: ProcIo = .{};
    var have_wchar = false;
    var it = std.mem.tokenizeScalar(u8, readProc("/proc/self/io", &buf), '\n');
    while (it.next()) |line| {
        const c = std.mem.indexOfScalar(u8, line, ':') orelse continue;
        const v = std.fmt.parseInt(u64, std.mem.trim(u8, line[c + 1 ..], " "), 10) catch continue;
        const k = line[0..c];
        if (std.mem.eql(u8, k, "wchar")) {
            r.wchar = v;
            have_wchar = true;
        }
        if (std.mem.eql(u8, k, "write_bytes")) r.write_bytes = v;
        if (std.mem.eql(u8, k, "syscw")) r.syscw = v;
    }
    if (!have_wchar) fatal("missing wchar in /proc/self/io", .{});
    return r;
}

/// Fails the build if the process has a writable shared mapping of a file other than a lock or shared-memory
/// file: a store writing through `mmap` would hide its writes from `wchar` (README.md "Rows").
fn checkMaps() void {
    var buf: [1 << 16]u8 = undefined;
    var it = std.mem.tokenizeScalar(u8, readProc("/proc/self/maps", &buf), '\n');
    while (it.next()) |line| {
        var f = std.mem.tokenizeScalar(u8, line, ' ');
        _ = f.next(); // address
        const perms = f.next() orelse continue;
        for (0..3) |_| _ = f.next(); // offset, device, inode
        const path = f.rest();
        if (perms.len < 4 or perms[1] != 'w' or perms[3] != 's' or path.len == 0 or path[0] != '/') continue;
        const ok = [_][]const u8{ "-shm", ".lck", "lock.mdb", ".lock" };
        for (ok) |suffix| {
            if (std.mem.endsWith(u8, path, suffix)) break;
        } else fatal("writable shared mapping of {s}: its writes don't count in wchar", .{path});
    }
}

/// One process, one store: global counters.
const Stats = struct {
    busy: u64 = 0, // waits for the writer lock
    busy_ns: u64 = 0,
    errors: u64 = 0, // failed calls (a put lost to a lock timeout counts here too)
    ckpt: u64 = 0, // sqlite: WAL truncation attempts
};
var g_stats: Stats = .{};

// ---------------------------------------------------------------- backends
// Each: `open(o, a) *Self`; `get` answers a prefix of `keys` as kstash's `get_many` does: sets `lens[i]` (value
// length or MISS) and packs the values found into `out` in key order, stopping before a value that doesn't fit;
// returns how many keys it answered (room for the next value guarantees progress) and marks in `stale` the hits
// whose last-used time needs a refresh; `put` publishes `keys` with the packed `vals` and refreshes `stale`; `close`.
// sqlite, lmdb, mdbx: the gets of a build share one read transaction, ended by `put` or `close`.

const sqlite3 = opaque {};
const stmt_t = opaque {};
extern fn sqlite3_open_v2(filename: [*:0]const u8, db: *?*sqlite3, flags: c_int, vfs: ?[*:0]const u8) c_int;
extern fn sqlite3_exec(db: *sqlite3, sql: [*:0]const u8, cb: ?*const anyopaque, arg: ?*anyopaque, err: ?*?[*:0]u8) c_int;
extern fn sqlite3_prepare_v2(db: *sqlite3, sql: [*:0]const u8, n: c_int, stmt: *?*stmt_t, tail: ?*?[*]const u8) c_int;
extern fn sqlite3_bind_blob(s: *stmt_t, idx: c_int, data: ?*const anyopaque, n: c_int, destructor: ?*const anyopaque) c_int;
extern fn sqlite3_bind_int64(s: *stmt_t, idx: c_int, v: i64) c_int;
extern fn sqlite3_step(s: *stmt_t) c_int;
extern fn sqlite3_reset(s: *stmt_t) c_int;
extern fn sqlite3_column_blob(s: *stmt_t, i: c_int) ?[*]const u8;
extern fn sqlite3_column_bytes(s: *stmt_t, i: c_int) c_int;
extern fn sqlite3_column_int64(s: *stmt_t, i: c_int) i64;
extern fn sqlite3_changes(db: *sqlite3) c_int;
extern fn sqlite3_finalize(s: *stmt_t) c_int;
extern fn sqlite3_busy_handler(db: *sqlite3, cb: ?*const fn (?*anyopaque, c_int) callconv(.c) c_int, arg: ?*anyopaque) c_int;
extern fn sqlite3_errmsg(db: *sqlite3) [*:0]const u8;
extern fn sqlite3_close(db: *sqlite3) c_int;
extern fn sqlite3_db_config(db: *sqlite3, op: c_int, ...) c_int;
extern fn usleep(us: c_uint) c_int;

const SQLITE_ROW = 100;
const SQLITE_DONE = 101;
const SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE = 1006;

// SQLite's own busy_timeout delays (sqliteDefaultBusyCallback), 5 s total.
const busy_delays_ms = [_]u32{ 1, 2, 5, 10, 15, 20, 25, 25, 25, 50, 50, 100 };
var g_busyus: u32 = 0;

fn busyHandler(_: ?*anyopaque, n: c_int) callconv(.c) c_int {
    const i: usize = @intCast(n);
    const t0 = nowNs();
    defer {
        g_stats.busy += 1;
        g_stats.busy_ns += nowNs() - t0;
    }
    if (g_busyus != 0) {
        if (i * g_busyus >= 5_000_000) return 0;
        _ = usleep(g_busyus);
        return 1;
    }
    var total: u32 = 0;
    for (busy_delays_ms[0..@min(i, busy_delays_ms.len)]) |d| total += d;
    if (i >= busy_delays_ms.len) total += 100 * @as(u32, @intCast(i - busy_delays_ms.len));
    if (total >= 5000) return 0;
    _ = usleep(1000 * if (i < busy_delays_ms.len) busy_delays_ms[i] else 100);
    return 1;
}

/// One WAL database for the machine: `e(key, value, used)` + an index on `used` for eviction, a byte counter
/// in `meta`; evicts oldest-used down to 95% of the budget when a commit passes it.
const Sql = struct {
    db: *sqlite3,
    get_st: *stmt_t,
    ins: *stmt_t,
    touch: *stmt_t,
    budget: u64,
    wal_path: [:0]const u8,
    walcap: u64,
    reading: bool = false,

    fn check(db: *sqlite3, rc: c_int, what: []const u8) void {
        if (rc != 0 and rc != SQLITE_ROW and rc != SQLITE_DONE) {
            std.debug.print("sqlite {s}: {d} {s}\n", .{ what, rc, sqlite3_errmsg(db) });
            g_stats.errors += 1;
        }
    }

    fn exec(s: *Sql, sql: [*:0]const u8) void {
        check(s.db, sqlite3_exec(s.db, sql, null, null, null), std.mem.span(sql));
    }

    fn execf(s: *Sql, comptime fmt: []const u8, args: anytype) void {
        var buf: [128]u8 = undefined;
        s.exec((std.fmt.bufPrintSentinel(&buf, fmt, args, 0) catch unreachable).ptr);
    }

    fn prep(db: *sqlite3, sql: [*:0]const u8) *stmt_t {
        var st: ?*stmt_t = null;
        if (sqlite3_prepare_v2(db, sql, -1, &st, null) != 0) fatal("sqlite prepare {s}: {s}", .{ sql, sqlite3_errmsg(db) });
        return st.?;
    }

    fn open(o: Opts, a: std.mem.Allocator) *Sql {
        const path = std.fmt.allocPrintSentinel(a, "{s}/cache.db", .{o.dir}, 0) catch unreachable;
        var db: ?*sqlite3 = null;
        if (sqlite3_open_v2(path, &db, 2 | 4, null) != 0) fatal("sqlite open {s}", .{path}); // READWRITE | CREATE
        _ = sqlite3_busy_handler(db.?, busyHandler, null);
        // The last connection out checkpoints and deletes the WAL (3 fdatasyncs, ~2 ms), and with one build at a
        // time every build is the last out. Without that, the next opener's WAL recovery forgets what was
        // checkpointed and autocheckpoint copies the whole WAL again at every commit: pair with `walcap`.
        if (o.nockpt and sqlite3_db_config(db.?, SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, @as(c_int, 1), @as(?*c_int, null)) != 0)
            fatal("sqlite NO_CKPT_ON_CLOSE unavailable", .{});
        g_busyus = o.busyus;
        const s = a.create(Sql) catch unreachable;
        s.* = .{ .db = db.?, .get_st = undefined, .ins = undefined, .touch = undefined, .budget = o.mib << 20, .wal_path = std.fmt.allocPrintSentinel(a, "{s}/cache.db-wal", .{o.dir}, 0) catch unreachable, .walcap = o.walcap };
        s.execf("PRAGMA page_size={d}", .{o.page});
        // Concurrent first opens: switching to WAL takes an exclusive lock that the busy handler doesn't
        // wait for; retry (WAL is persistent, so only creators race).
        var tries: u32 = 0;
        while (sqlite3_exec(s.db, "PRAGMA journal_mode=WAL", null, null, null) != 0) : (tries += 1) {
            if (tries == 1000) fatal("sqlite WAL: {s}", .{sqlite3_errmsg(s.db)});
            g_stats.busy += 1;
            const t0 = nowNs();
            _ = usleep(1000);
            g_stats.busy_ns += nowNs() - t0;
        }
        s.exec("PRAGMA synchronous=NORMAL");
        if (o.mmap != 0) s.execf("PRAGMA mmap_size={d}", .{o.mmap});
        s.exec("CREATE TABLE IF NOT EXISTS e(key BLOB PRIMARY KEY, value BLOB NOT NULL, used INTEGER NOT NULL);" ++
            "CREATE INDEX IF NOT EXISTS e_used ON e(used);" ++
            "CREATE TABLE IF NOT EXISTS meta(id INTEGER PRIMARY KEY, bytes INTEGER NOT NULL)");
        // Seed the counter once: an INSERT on every open would take the writer lock (open p95 3 ms at K = 12).
        const seeded = prep(s.db, "SELECT 1 FROM meta WHERE id=0");
        const have = sqlite3_step(seeded) == SQLITE_ROW;
        _ = sqlite3_finalize(seeded);
        if (!have) s.exec("INSERT OR IGNORE INTO meta VALUES(0, 0)");
        s.get_st = prep(s.db, "SELECT value, used FROM e WHERE key=?");
        s.ins = prep(s.db, "INSERT OR IGNORE INTO e(key, value, used) VALUES(?,?,?)");
        s.touch = prep(s.db, "UPDATE e SET used=? WHERE key=?");
        return s;
    }

    fn get(s: *Sql, keys: []const Key, out: []u8, lens: []u32, stale: []bool, now: i64, refresh: u32) usize {
        if (!s.reading) s.exec("BEGIN");
        s.reading = true;
        var off: usize = 0;
        for (keys, lens, stale, 0..) |*k, *len, *st, i| {
            len.* = MISS;
            _ = sqlite3_bind_blob(s.get_st, 1, k, 32, null);
            defer _ = sqlite3_reset(s.get_st);
            const rc = sqlite3_step(s.get_st);
            if (rc != SQLITE_ROW) {
                check(s.db, rc, "get");
                continue;
            }
            const n: usize = @intCast(sqlite3_column_bytes(s.get_st, 0));
            if (n > out.len - off) return i;
            if (n > 0) @memcpy(out[off..][0..n], sqlite3_column_blob(s.get_st, 0).?[0..n]);
            off += n;
            len.* = @intCast(n);
            st.* = now - sqlite3_column_int64(s.get_st, 1) > refresh;
        }
        return keys.len;
    }

    fn endRead(s: *Sql) void {
        if (s.reading) s.exec("COMMIT");
        s.reading = false;
    }

    fn put(s: *Sql, keys: []const Key, vals: []const u8, lens: []const u32, stale: []const Key, now: i64) void {
        s.endRead();
        if (keys.len + stale.len == 0) return;
        const rc = sqlite3_exec(s.db, "BEGIN IMMEDIATE", null, null, null);
        if (rc != 0) {
            check(s.db, rc, "BEGIN IMMEDIATE");
            return; // never run a batch as individual autocommit statements after a lock timeout
        }
        var added: u64 = 0;
        var off: usize = 0;
        for (keys, lens) |*k, len| {
            _ = sqlite3_bind_blob(s.ins, 1, k, 32, null);
            _ = sqlite3_bind_blob(s.ins, 2, vals[off..].ptr, @intCast(len), null);
            _ = sqlite3_bind_int64(s.ins, 3, now);
            check(s.db, sqlite3_step(s.ins), "insert");
            _ = sqlite3_reset(s.ins);
            if (sqlite3_changes(s.db) > 0) added += len + 40;
            off += len;
        }
        for (stale) |*k| {
            _ = sqlite3_bind_int64(s.touch, 1, now);
            _ = sqlite3_bind_blob(s.touch, 2, k, 32, null);
            check(s.db, sqlite3_step(s.touch), "touch");
            _ = sqlite3_reset(s.touch);
        }
        s.account(added);
        s.exec("COMMIT");
        s.capWal();
    }

    /// Inside the write transaction: account `added` bytes, evict oldest past the budget.
    fn account(s: *Sql, added: u64) void {
        s.execf("UPDATE meta SET bytes=bytes+{d} WHERE id=0", .{added});
        const q = prep(s.db, "SELECT bytes FROM meta WHERE id=0");
        defer _ = sqlite3_finalize(q);
        if (sqlite3_step(q) != SQLITE_ROW) return;
        var total: u64 = @intCast(sqlite3_column_int64(q, 0));
        if (total <= s.budget) return;
        // Evict down to 95% of the budget, oldest first, in chunks.
        const target = s.budget / 20 * 19;
        const sel = prep(s.db, "SELECT rowid, length(value) FROM e ORDER BY used LIMIT 512");
        defer _ = sqlite3_finalize(sel);
        const del = prep(s.db, "DELETE FROM e WHERE rowid=?");
        defer _ = sqlite3_finalize(del);
        var ids: std.ArrayList(i64) = .empty;
        defer ids.deinit(std.heap.c_allocator);
        while (total > target) {
            ids.clearRetainingCapacity();
            var freed: u64 = 0;
            while (sqlite3_step(sel) == SQLITE_ROW and total - freed > target) {
                ids.append(std.heap.c_allocator, sqlite3_column_int64(sel, 0)) catch unreachable;
                freed += @as(u64, @intCast(sqlite3_column_int64(sel, 1))) + 40;
            }
            _ = sqlite3_reset(sel);
            if (ids.items.len == 0) break;
            for (ids.items) |id| {
                _ = sqlite3_bind_int64(del, 1, id);
                _ = sqlite3_step(del);
                _ = sqlite3_reset(del);
            }
            total -|= freed;
        }
        s.execf("UPDATE meta SET bytes={d} WHERE id=0", .{total});
    }

    /// After a commit and at close: bound the WAL (it never shrinks by itself, and grows while writers and readers
    /// overlap).
    fn capWal(s: *Sql) void {
        if (s.walcap == 0) return;
        var stx: linux.Statx = undefined;
        if (linux.statx(linux.AT.FDCWD, s.wal_path, 0, .{ .SIZE = true }, &stx) != 0) return;
        if (stx.size <= s.walcap << 10) return;
        g_stats.ckpt += 1;
        // Don't wait for readers while holding the writer lock: if one is in the WAL, a later commit or close retries.
        _ = sqlite3_busy_handler(s.db, null, null);
        s.exec("PRAGMA wal_checkpoint(TRUNCATE)"); // busy is a result row, not an error
        _ = sqlite3_busy_handler(s.db, busyHandler, null);
    }

    fn close(s: *Sql) void {
        s.endRead();
        s.capWal(); // a WAL left over 1 MiB (by a fill, or readers at the last commit) would be read by every opener
        _ = sqlite3_finalize(s.get_st);
        _ = sqlite3_finalize(s.ins);
        _ = sqlite3_finalize(s.touch);
        _ = sqlite3_close(s.db);
    }
};

// Tables: `e` key -> [u64 used LE][value]; `lru` [u64 used BE][key] -> "" (oldest first);
// `meta` "bytes" -> u64 (value + 40 per entry, as the SQLite backend counts).

const LmdbApi = struct {
    const name = "lmdb";
    const Val = extern struct { size: usize, data: ?[*]u8 };
    const NOTFOUND = -30798;
    const KEYEXIST = -30799;
    extern fn mdb_env_create(env: *?*anyopaque) c_int;
    extern fn mdb_env_set_mapsize(env: *anyopaque, size: usize) c_int;
    extern fn mdb_env_set_maxdbs(env: *anyopaque, n: c_uint) c_int;
    extern fn mdb_env_set_maxreaders(env: *anyopaque, n: c_uint) c_int;
    extern fn mdb_env_open(env: *anyopaque, path: [*:0]const u8, flags: c_uint, mode: c_uint) c_int;
    extern fn mdb_txn_begin(env: *anyopaque, parent: ?*anyopaque, flags: c_uint, txn: *?*anyopaque) c_int;
    extern fn mdb_txn_commit(txn: *anyopaque) c_int;
    extern fn mdb_txn_abort(txn: *anyopaque) void;
    extern fn mdb_dbi_open(txn: *anyopaque, name: ?[*:0]const u8, flags: c_uint, dbi: *u32) c_int;
    extern fn mdb_get(txn: *anyopaque, dbi: u32, key: *Val, data: *Val) c_int;
    extern fn mdb_put(txn: *anyopaque, dbi: u32, key: *Val, data: *Val, flags: c_uint) c_int;
    extern fn mdb_del(txn: *anyopaque, dbi: u32, key: *Val, data: ?*Val) c_int;
    extern fn mdb_cursor_open(txn: *anyopaque, dbi: u32, cur: *?*anyopaque) c_int;
    extern fn mdb_cursor_get(cur: *anyopaque, key: *Val, data: *Val, op: c_int) c_int;
    extern fn mdb_cursor_del(cur: *anyopaque, flags: c_uint) c_int;
    extern fn mdb_cursor_close(cur: *anyopaque) void;
    extern fn mdb_reader_check(env: *anyopaque, dead: *c_int) c_int;
    extern fn mdb_strerror(err: c_int) [*:0]const u8;
    extern fn mdb_env_close(env: *anyopaque) void;

    fn configure(env: *anyopaque, o: Opts) c_uint {
        _ = mdb_env_set_mapsize(env, 64 << 30);
        _ = mdb_env_set_maxdbs(env, 4);
        _ = mdb_env_set_maxreaders(env, 1024);
        const sync: c_uint = switch (o.kvsync) {
            0 => 0x10000, // MDB_NOSYNC
            1 => 0x40000, // MDB_NOMETASYNC
            else => 0,
        };
        return sync | (if (o.rdahead) @as(c_uint, 0) else 0x800000); // MDB_NORDAHEAD
    }
    fn writing(_: *anyopaque, _: u64) void {}
    fn close(env: *anyopaque) void {
        mdb_env_close(env);
    }
    const env_create = mdb_env_create;
    const env_open = mdb_env_open;
    const begin = mdb_txn_begin;
    const commit = mdb_txn_commit;
    fn abort(t: *anyopaque) void {
        mdb_txn_abort(t);
    }
    const dbi_open = mdb_dbi_open;
    const get = mdb_get;
    const put = mdb_put;
    const del = mdb_del;
    const cursor_open = mdb_cursor_open;
    const cursor_get = mdb_cursor_get;
    const cursor_del = mdb_cursor_del;
    const cursor_close = mdb_cursor_close;
    const reader_check = mdb_reader_check;
    const strerror = mdb_strerror;
};

const MdbxApi = struct {
    const name = "mdbx";
    const Val = extern struct { data: ?[*]u8, size: usize }; // struct iovec
    const NOTFOUND = -30798;
    const KEYEXIST = -30799;
    extern fn mdbx_env_create(env: *?*anyopaque) c_int;
    extern fn mdbx_env_set_geometry(env: *anyopaque, lower: isize, now: isize, upper: isize, growth: isize, shrink: isize, pagesize: isize) c_int;
    extern fn mdbx_env_set_option(env: *anyopaque, opt: c_int, v: u64) c_int;
    extern fn mdbx_env_open(env: *anyopaque, path: [*:0]const u8, flags: c_uint, mode: c_uint) c_int;
    extern fn mdbx_txn_begin_ex(env: *anyopaque, parent: ?*anyopaque, flags: c_uint, txn: *?*anyopaque, ctx: ?*anyopaque) c_int;
    extern fn mdbx_txn_commit_ex(txn: *anyopaque, latency: ?*anyopaque) c_int;
    extern fn mdbx_txn_abort_ex(txn: *anyopaque, latency: ?*anyopaque) c_int;
    extern fn mdbx_dbi_open(txn: *anyopaque, name: ?[*:0]const u8, flags: c_uint, dbi: *u32) c_int;
    extern fn mdbx_get(txn: *anyopaque, dbi: u32, key: *Val, data: *Val) c_int;
    extern fn mdbx_put(txn: *anyopaque, dbi: u32, key: *Val, data: *Val, flags: c_uint) c_int;
    extern fn mdbx_del(txn: *anyopaque, dbi: u32, key: *Val, data: ?*Val) c_int;
    extern fn mdbx_cursor_open(txn: *anyopaque, dbi: u32, cur: *?*anyopaque) c_int;
    extern fn mdbx_cursor_get(cur: *anyopaque, key: *Val, data: *Val, op: c_int) c_int;
    extern fn mdbx_cursor_del(cur: *anyopaque, flags: c_uint) c_int;
    extern fn mdbx_cursor_close(cur: *anyopaque) void;
    extern fn mdbx_reader_check(env: *anyopaque, dead: *c_int) c_int;
    extern fn mdbx_strerror(err: c_int) [*:0]const u8;
    extern fn mdbx_setup_debug(level: c_int, flags: c_int, logger: usize) c_int;
    extern fn mdbx_env_close_ex(env: *anyopaque, dont_sync: bool) c_int;

    fn configure(env: *anyopaque, o: Opts) c_uint {
        _ = mdbx_setup_debug(1, -1, std.math.maxInt(usize)); // errors only
        _ = mdbx_env_set_geometry(env, -1, -1, 64 << 30, 16 << 20, 64 << 20, -1); // upper 64 GiB, grow 16 MiB, shrink 64 MiB, OS page
        _ = mdbx_env_set_option(env, 0, 4); // MDBX_opt_max_db
        _ = mdbx_env_set_option(env, 1, 1024); // MDBX_opt_max_readers
        const sync: c_uint = switch (o.kvsync) {
            0 => 0x10000, // MDBX_SAFE_NOSYNC
            1 => 0x40000, // MDBX_NOMETASYNC
            3 => 0x110000, // MDBX_UTTERLY_NOSYNC (as LMDB's MDB_NOSYNC: a system crash may corrupt)
            else => 0,
        };
        return sync | (if (o.rdahead) @as(c_uint, 0) else 0x800000); // MDBX_NORDAHEAD
    }
    /// In a write transaction: sync once `syncbytes` are unsynced (shared by all processes on the store), as
    /// kstash syncs at each roll. Set outside one, a new value syncs at once, and every build that finds the
    /// store closed sets it anew (it lives in the lock file): ~6 ms per open.
    fn writing(env: *anyopaque, syncbytes: u64) void {
        if (syncbytes == 0) return;
        const rc = mdbx_env_set_option(env, 2, syncbytes); // MDBX_opt_sync_bytes
        if (rc != 0) fatal("mdbx sync_bytes: {s}", .{mdbx_strerror(rc)});
    }
    /// A process exit without a sync, as after the other backends' builds (durability is `kvsync`'s).
    fn close(env: *anyopaque) void {
        _ = mdbx_env_close_ex(env, true);
    }
    const env_create = mdbx_env_create;
    const env_open = mdbx_env_open;
    fn begin(env: *anyopaque, parent: ?*anyopaque, flags: c_uint, txn: *?*anyopaque) c_int {
        return mdbx_txn_begin_ex(env, parent, flags, txn, null);
    }
    fn commit(t: *anyopaque) c_int {
        return mdbx_txn_commit_ex(t, null);
    }
    fn abort(t: *anyopaque) void {
        _ = mdbx_txn_abort_ex(t, null);
    }
    const dbi_open = mdbx_dbi_open;
    const get = mdbx_get;
    const put = mdbx_put;
    const del = mdbx_del;
    const cursor_open = mdbx_cursor_open;
    const cursor_get = mdbx_cursor_get;
    const cursor_del = mdbx_cursor_del;
    const cursor_close = mdbx_cursor_close;
    const reader_check = mdbx_reader_check;
    const strerror = mdbx_strerror;
};

/// The whole cache on a memory-mapped B+tree: what a user writes on top of LMDB or libmdbx (neither evicts,
/// counts bytes or keeps last-used times).
fn Kv(comptime A: type) type {
    return struct {
        env: *anyopaque,
        main: u32,
        lru: u32,
        meta: u32,
        budget: u64,
        syncbytes: u64,
        buf: []u8,
        rtxn: ?*anyopaque = null,

        const Self = @This();
        const RDONLY = 0x20000;
        const CREATE = 0x40000;
        const NOOVERWRITE = 0x10;
        const FIRST = 0;

        fn v(p: []const u8) A.Val {
            return .{ .size = p.len, .data = @constCast(p.ptr) };
        }
        fn slice(x: A.Val) []u8 {
            return x.data.?[0..x.size];
        }
        fn chk(rc: c_int, what: []const u8) bool {
            if (rc == 0) return true;
            std.debug.print("{s} {s}: {d} {s}\n", .{ A.name, what, rc, A.strerror(rc) });
            g_stats.errors += 1;
            return false;
        }
        fn lruKey(out: *[40]u8, used: i64, key: *const Key) void {
            std.mem.writeInt(u64, out[0..8], @bitCast(used), .big);
            out[8..].* = key.*;
        }

        fn open(o: Opts, a: std.mem.Allocator) *Self {
            const path = std.fmt.allocPrintSentinel(a, "{s}", .{o.dir}, 0) catch unreachable;
            const start = if (A == MdbxApi) nowNs() else 0;
            var env: ?*anyopaque = null;
            while (true) {
                if (A.env_create(&env) != 0) fatal("{s} env_create", .{A.name});
                const flags = A.configure(env.?, o);
                const rc = A.env_open(env.?, path, flags, 0o644);
                if (rc == 0) break;
                // libmdbx's lck_seize can exhaust its nonblocking data-file lock attempts during
                // concurrent opens/closes. Discard the failed handle; charge all retries to open.
                if (A != MdbxApi or rc != @backingInt(linux.E.AGAIN) or nowNs() - start >= std.time.ns_per_s)
                    fatal("{s} open: {s}", .{ A.name, A.strerror(rc) });
                A.close(env.?);
                _ = usleep(1000);
            }
            var dead: c_int = 0;
            _ = A.reader_check(env.?, &dead); // clears reader slots of dead processes, as a real user must
            const s = a.create(Self) catch unreachable;
            s.* = .{ .env = env.?, .main = 0, .lru = 0, .meta = 0, .budget = o.mib << 20, .syncbytes = o.syncbytes, .buf = a.alloc(u8, 16384 + 8) catch unreachable };
            // Tables exist after the first process: open them in a read transaction (no write lock).
            var t: ?*anyopaque = null;
            _ = A.begin(s.env, null, RDONLY, &t);
            if (A.dbi_open(t.?, "e", 0, &s.main) == 0 and A.dbi_open(t.?, "lru", 0, &s.lru) == 0 and A.dbi_open(t.?, "meta", 0, &s.meta) == 0) {
                _ = A.commit(t.?);
                return s;
            }
            A.abort(t.?);
            _ = A.begin(s.env, null, 0, &t);
            _ = chk(A.dbi_open(t.?, "e", CREATE, &s.main), "dbi e");
            _ = chk(A.dbi_open(t.?, "lru", CREATE, &s.lru), "dbi lru");
            _ = chk(A.dbi_open(t.?, "meta", CREATE, &s.meta), "dbi meta");
            _ = chk(A.commit(t.?), "commit dbi");
            return s;
        }

        fn get(s: *Self, keys: []const Key, out: []u8, lens: []u32, stale: []bool, now: i64, refresh: u32) usize {
            if (s.rtxn == null and !chk(A.begin(s.env, null, RDONLY, &s.rtxn), "begin read")) {
                @memset(lens, MISS);
                return keys.len;
            }
            const t = s.rtxn;
            var off: usize = 0;
            for (keys, lens, stale, 0..) |*key, *len, *st, i| {
                len.* = MISS;
                var k = v(key);
                var d: A.Val = undefined;
                const rc = A.get(t.?, s.main, &k, &d);
                if (rc != 0) {
                    if (rc != A.NOTFOUND) _ = chk(rc, "get");
                    continue;
                }
                const x = slice(d);
                if (x.len < 8) {
                    g_stats.errors += 1;
                    continue;
                }
                if (x.len - 8 > out.len - off) return i;
                @memcpy(out[off..][0 .. x.len - 8], x[8..]);
                off += x.len - 8;
                len.* = @intCast(x.len - 8);
                const used: i64 = @bitCast(std.mem.readInt(u64, x[0..8], .little));
                st.* = now - used > refresh;
            }
            return keys.len;
        }

        fn endRead(s: *Self) void {
            if (s.rtxn) |t| A.abort(t);
            s.rtxn = null;
        }

        fn put(s: *Self, keys: []const Key, vals: []const u8, lens: []const u32, stale: []const Key, now: i64) void {
            s.endRead();
            if (keys.len + stale.len == 0) return;
            var t: ?*anyopaque = null;
            const t0 = nowNs();
            if (!chk(A.begin(s.env, null, 0, &t), "begin write")) return;
            const dt = nowNs() - t0;
            A.writing(s.env, s.syncbytes);
            if (dt > 50_000) { // waited for the writer lock
                g_stats.busy += 1;
                g_stats.busy_ns += dt;
            }
            var added: u64 = 0;
            var off: usize = 0;
            for (keys, lens) |*k, len| {
                added += s.insert(t.?, k, vals[off..][0..len], now);
                off += len;
            }
            for (stale) |*k| s.touchKey(t.?, k, now);
            s.account(t.?, added);
            _ = chk(A.commit(t.?), "commit");
        }

        fn insert(s: *Self, t: *anyopaque, key: *const Key, val: []const u8, now: i64) u64 {
            std.mem.writeInt(u64, s.buf[0..8], @bitCast(now), .little);
            @memcpy(s.buf[8..][0..val.len], val);
            var k = v(key);
            var d = v(s.buf[0 .. 8 + val.len]);
            const rc = A.put(t, s.main, &k, &d, NOOVERWRITE);
            if (rc == A.KEYEXIST) return 0; // a concurrent worktree published it
            if (!chk(rc, "put")) return 0;
            var lk: [40]u8 = undefined;
            lruKey(&lk, now, key);
            var k2 = v(&lk);
            var e = v("");
            _ = chk(A.put(t, s.lru, &k2, &e, 0), "put lru");
            return val.len + 32 + 8;
        }

        /// A hit whose last-used time is stale: move it in the index (rewrites the value).
        fn touchKey(s: *Self, t: *anyopaque, key: *const Key, now: i64) void {
            var k = v(key);
            var d: A.Val = undefined;
            if (A.get(t, s.main, &k, &d) != 0) return;
            const x = slice(d);
            const old: i64 = @bitCast(std.mem.readInt(u64, x[0..8], .little));
            @memcpy(s.buf[8..x.len], x[8..]);
            std.mem.writeInt(u64, s.buf[0..8], @bitCast(now), .little);
            var lk: [40]u8 = undefined;
            lruKey(&lk, old, key);
            var k2 = v(&lk);
            _ = A.del(t, s.lru, &k2, null);
            var nd = v(s.buf[0..x.len]);
            _ = chk(A.put(t, s.main, &k, &nd, 0), "touch put");
            lruKey(&lk, now, key);
            var e = v("");
            _ = chk(A.put(t, s.lru, &k2, &e, 0), "touch lru");
        }

        /// Inside the write transaction: account `added` bytes, evict oldest past the budget.
        fn account(s: *Self, t: *anyopaque, added: u64) void {
            var mk = v("bytes");
            var d: A.Val = undefined;
            var total: u64 = if (A.get(t, s.meta, &mk, &d) == 0) std.mem.readInt(u64, slice(d)[0..8], .little) else 0;
            total += added;
            if (total > s.budget) {
                const target = s.budget / 20 * 19;
                var cur: ?*anyopaque = null;
                _ = chk(A.cursor_open(t, s.lru, &cur), "cursor");
                var lk: A.Val = undefined;
                var e: A.Val = undefined;
                while (total > target and A.cursor_get(cur.?, &lk, &e, FIRST) == 0) {
                    var k = v(slice(lk)[8..40]);
                    var x: A.Val = undefined;
                    if (A.get(t, s.main, &k, &x) == 0) {
                        total -|= x.size - 8 + 40;
                        _ = chk(A.del(t, s.main, &k, null), "evict del");
                    }
                    _ = chk(A.cursor_del(cur.?, 0), "evict lru del");
                }
                A.cursor_close(cur.?);
            }
            var tb: [8]u8 = undefined;
            std.mem.writeInt(u64, &tb, total, .little);
            var nd = v(&tb);
            _ = chk(A.put(t, s.meta, &mk, &nd, 0), "meta");
        }

        fn close(s: *Self) void {
            s.endRead();
            A.close(s.env);
        }
    };
}

/// kstash through its C API (`kstash.h`): batch get and put; eviction, recency and checks are the library's.
/// Built only when `bench/build.sh` finds `libkstash.a`; else the stub stands in and `open` refuses.
const Ks = if (@hasDecl(kc, "stub")) KsStub else KsReal;

const KsStub = struct {
    fn open(_: Opts, _: std.mem.Allocator) *KsStub {
        fatal("kstash backend not built: build libkstash (tools/kova build --release), then rerun bench/build.sh", .{});
    }
    fn get(_: *KsStub, _: []const Key, _: []u8, _: []u32, _: []bool, _: i64, _: u32) usize {
        unreachable;
    }
    fn put(_: *KsStub, _: []const Key, _: []const u8, _: []const u32, _: []const Key, _: i64) void {}
    fn close(_: *KsStub) void {}
};

const KsReal = struct {
    h: *kc.Kstash,

    fn open(o: Opts, a: std.mem.Allocator) *KsReal {
        var status: i32 = 0;
        const opts: kc.KstashOptions = .{ .budget = o.mib << 20, .lock_timeout_ms = 0, .flags = if (o.seal) kc.KSTASH_SYNC_SEAL else 0 };
        const h = kc.kstash_open(o.dir.ptr, o.dir.len, opts, &status) orelse fatal("kstash open: status {d}", .{status});
        const s = a.create(KsReal) catch unreachable;
        s.* = .{ .h = h };
        return s;
    }

    fn get(s: *KsReal, keys: []const Key, out: []u8, lens: []u32, _: []bool, _: i64, _: u32) usize {
        const n = kc.kstash_get_many(s.h, @ptrCast(keys.ptr), keys.len * 32, out.ptr, out.len, lens.ptr, lens.len);
        if (n >= 0) return @intCast(n);
        std.debug.print("kstash get_many: {d}\n", .{n});
        g_stats.errors += 1;
        @memset(lens, MISS);
        return keys.len;
    }

    fn put(s: *KsReal, keys: []const Key, vals: []const u8, lens: []const u32, _: []const Key, _: i64) void {
        if (keys.len == 0) return;
        const rc = kc.kstash_put_many(s.h, @ptrCast(keys.ptr), keys.len * 32, vals.ptr, vals.len, lens.ptr, lens.len);
        if (rc != kc.KSTASH_OK) {
            std.debug.print("kstash put_many: {d}\n", .{rc});
            g_stats.errors += 1;
        }
    }

    fn close(s: *KsReal) void {
        var st: kc.KstashStats = undefined;
        kc.kstash_stats(s.h, &st);
        if (st.lock_wait_ns > 50_000) g_stats.busy += 1; // as LMDB and libmdbx count: waits > 50 µs
        g_stats.busy_ns += st.lock_wait_ns;
        g_stats.errors += st.verify_failures; // read as misses; nothing damages the store here, so worth a look
        kc.kstash_close(s.h);
    }
};

const Backend = union(enum) {
    sqlite: *Sql,
    lmdb: *Kv(LmdbApi),
    mdbx: *Kv(MdbxApi),
    kstash: *Ks,

    fn open(o: Opts, a: std.mem.Allocator) Backend {
        const u = @typeInfo(Backend).@"union";
        inline for (u.field_names, u.field_types) |name, T| {
            if (std.mem.eql(u8, o.backend, name)) return @unionInit(Backend, name, @typeInfo(T).pointer.child.open(o, a));
        }
        fatal("backend= sqlite | lmdb | mdbx | kstash, not '{s}'", .{o.backend});
    }
};

// ---------------------------------------------------------------- modes

fn build(a: std.mem.Allocator, o: Opts, out: *Io.Writer) !void {
    var w = Workload.init(a, o, o.wt);
    for (1..o.build + 1) |e| w.edit(@intCast(e));
    const n = w.bodies.len;
    const keys = try a.alloc(Key, n);
    for (keys, 0..) |*k, j| k.* = w.key(j);
    const lens = try a.alloc(u32, n);
    const stale = try a.alloc(bool, n);
    @memset(stale, false);
    // The caller's buffer for values: a compiler consumes one window, then asks for the next keys. 1 MiB (kstash's
    // largest value) mostly stays in cache; packing all ~5 MB at once would time memory bandwidth, not the store.
    const window = try a.alloc(u8, o.window);
    @memset(window, 0); // fault its pages in now
    var expect: [16384]u8 = undefined;
    var hits: u64 = 0;
    var wrong: u64 = 0;
    const now = wallSec();

    const io0 = procIo();
    const t0 = nowNs();
    const be = Backend.open(o, a);
    const t1 = nowNs();
    var lookup_ns: u64 = 0;
    var done: usize = 0;
    while (done < n) {
        const tg = nowNs();
        const got = switch (be) {
            inline else => |s| s.get(keys[done..], window, lens[done..], stale[done..], now, o.hitrefresh),
        };
        lookup_ns += nowNs() - tg;
        if (got == 0) fatal("window={d} is smaller than a value", .{o.window});
        // Check the window's hits (untimed): exactly the bytes put for the key, or a miss.
        var off: usize = 0;
        for (keys[done..][0..got], lens[done..][0..got], w.bodies[done..][0..got]) |*k, len, b| {
            if (len == MISS) continue;
            hits += 1;
            fillValue(expect[0..b.size], k);
            if (len != b.size or !std.mem.eql(u8, window[off..][0..len], expect[0..b.size])) wrong += 1;
            off += len;
        }
        done += got;
    }

    // "Compile" the misses: their values, packed.
    var miss_keys: std.ArrayList(Key) = .empty;
    var miss_lens: std.ArrayList(u32) = .empty;
    var miss_vals: std.ArrayList(u8) = .empty;
    var stale_keys: std.ArrayList(Key) = .empty;
    for (keys, lens, stale, w.bodies) |*k, len, st, b| {
        if (st) try stale_keys.append(a, k.*);
        if (len != MISS) continue;
        try miss_keys.append(a, k.*);
        try miss_lens.append(a, b.size);
        fillValue(try miss_vals.addManyAsSlice(a, b.size), k);
    }

    const t3 = nowNs();
    switch (be) {
        inline else => |s| s.put(miss_keys.items, miss_vals.items, miss_lens.items, stale_keys.items, now),
    }
    const t4 = nowNs();
    checkMaps(); // untimed: wchar doesn't count writes through mappings
    const close_start = nowNs();
    switch (be) {
        inline else => |s| s.close(),
    }
    const t5 = nowNs();
    const io1 = procIo();
    try out.print("{{\"backend\":\"{s}\",\"wt\":{d},\"build\":{d},\"open_us\":{d},\"lookup_us\":{d},\"publish_us\":{d},\"close_us\":{d}," ++
        "\"hits\":{d},\"misses\":{d},\"wrong\":{d},\"put_bytes\":{d},\"busy\":{d},\"busy_us\":{d},\"errors\":{d},\"ckpt\":{d}," ++
        "\"wchar\":{d},\"write_bytes\":{d},\"syscw\":{d}}}\n", .{
        o.backend,                 o.wt,                              o.build,
        (t1 - t0) / 1000,          lookup_ns / 1000,                  (t4 - t3) / 1000,
        (t5 - close_start) / 1000, hits,                              miss_keys.items.len,
        wrong,                     miss_vals.items.len,               g_stats.busy,
        g_stats.busy_ns / 1000,    g_stats.errors,                    g_stats.ckpt,
        io1.wchar - io0.wchar,     io1.write_bytes - io0.write_bytes, io1.syscw - io0.syscw,
    });
}

fn fill(a: std.mem.Allocator, o: Opts, out: *Io.Writer) !void {
    if (o.count == 0 or o.batch == 0) fatal("fill needs count= and batch= > 0", .{});
    // scatter: this filler's share of worktree 0's cold-build entries, spread evenly over its puts.
    var share: std.ArrayList(u32) = .empty;
    var w: Workload = undefined;
    if (o.scatter != 0) {
        w = Workload.init(a, o, 0);
        var j: u32 = o.wt;
        while (j < o.bodies) : (j += o.scatter) try share.append(a, j);
    }
    const be = Backend.open(o, a);
    const nbatch = (o.count + o.batch - 1) / o.batch;
    const wall = wallSec();
    var keys: std.ArrayList(Key) = .empty;
    var lens: std.ArrayList(u32) = .empty;
    var vals: std.ArrayList(u8) = .empty;
    var q: usize = 0; // next share entry
    var win_ns: u64 = 0;
    var win_rows: u64 = 0;
    var win_max: u64 = 0;
    var b: u64 = 0;
    while (b < nbatch) : (b += 1) {
        keys.clearRetainingCapacity();
        lens.clearRetainingCapacity();
        vals.clearRetainingCapacity();
        const end = @min(o.count, (b + 1) * o.batch);
        var i = b * o.batch;
        while (i < end) : (i += 1) {
            const k = hashParts(&.{ 0x46494c4c, o.wt, i });
            const size = valueSize(i);
            try keys.append(a, k);
            try lens.append(a, size);
            fillValue(try vals.addManyAsSlice(a, size), &k);
            while (q < share.items.len and q * o.count / share.items.len <= i) : (q += 1) {
                const j = share.items[q];
                const sk = w.key(j);
                try keys.append(a, sk);
                try lens.append(a, w.bodies[j].size);
                fillValue(try vals.addManyAsSlice(a, w.bodies[j].size), &sk);
            }
        }
        // Older batches look older to the LRU backends, so they evict the fill first.
        const now = wall - @as(i64, @intCast(nbatch - b));
        const t0 = nowNs();
        switch (be) {
            inline else => |s| s.put(keys.items, vals.items, lens.items, &.{}, now),
        }
        // Charge the final close to this batch: it can retry a busy WAL checkpoint.
        if (b + 1 == nbatch) switch (be) {
            inline else => |s| s.close(),
        };
        const dt = nowNs() - t0;
        win_ns += dt;
        win_rows += keys.items.len;
        win_max = @max(win_max, dt);
        if (win_rows >= 10_000 or b + 1 == nbatch) {
            try out.print("{{\"wt\":{d},\"done\":{d},\"row_us\":{d:.2},\"batch_max_us\":{d},\"errors\":{d}}}\n", .{ o.wt, end, @as(f64, @floatFromInt(win_ns)) / @as(f64, @floatFromInt(win_rows)) / 1000, win_max / 1000, g_stats.errors });
            try out.flush();
            win_ns = 0;
            win_rows = 0;
            win_max = 0;
        }
    }
}

pub fn main(init: std.process.Init) !void {
    const io = init.io;
    const a = std.heap.c_allocator;
    const args = try init.minimal.args.toSlice(init.arena.allocator());
    if (args.len < 2) fatal("usage: bench build|fill key=value...", .{});
    const o = parseOpts(args[2..]);
    var obuf: [4096]u8 = undefined;
    var ow: Io.File.Writer = .initStreaming(.stdout(), io, &obuf);
    const out = &ow.interface;
    defer out.flush() catch {};
    if (std.mem.eql(u8, args[1], "build")) return build(a, o, out);
    if (std.mem.eql(u8, args[1], "fill")) return fill(a, o, out);
    fatal("mode: build | fill, not '{s}'", .{args[1]});
}
