//! Slice binding over the generated kstash.h (see examples/test.sh).
const std = @import("std");
const c = @import("kstash_c");

pub const Key = [32]u8;
pub const Options = c.KstashOptions;
pub const Stats = c.KstashStats;
pub const miss = c.KSTASH_MISS;
pub const max_value = c.KSTASH_MAX_VALUE;
pub const sync_seal = c.KSTASH_SYNC_SEAL;

fn failure(status: i32) error{ InvalidArgument, Busy, NoSpace, PermissionDenied, Io } {
    return switch (status) {
        c.KSTASH_ERR_ARG => error.InvalidArgument,
        c.KSTASH_ERR_BUSY => error.Busy,
        c.KSTASH_ERR_NOSPACE => error.NoSpace,
        c.KSTASH_ERR_PERM => error.PermissionDenied,
        else => error.Io,
    };
}

/// One thread at a time. Don't copy an open Store; close it once.
pub const Store = struct {
    handle: *c.Kstash,

    pub fn open(path: []const u8, options: Options) !Store {
        var status: i32 = undefined;
        return .{ .handle = c.kstash_open(path.ptr, path.len, options, &status) orelse return failure(status) };
    }

    pub fn close(self: *Store) void {
        c.kstash_close(self.handle);
        self.* = undefined;
    }

    /// Returns keys answered, including misses. Only consume that prefix of lens.
    pub fn getMany(self: *Store, keys: []const Key, out: []u8, lens: []u32) !usize {
        const bytes = std.mem.sliceAsBytes(keys);
        const n = c.kstash_get_many(self.handle, bytes.ptr, bytes.len, out.ptr, out.len, lens.ptr, lens.len);
        if (n < 0) return failure(@intCast(n));
        return @intCast(n);
    }

    /// Values are concatenated in key order; one length per key.
    pub fn putMany(self: *Store, keys: []const Key, values: []const u8, lens: []const u32) !void {
        const bytes = std.mem.sliceAsBytes(keys);
        const rc = c.kstash_put_many(self.handle, bytes.ptr, bytes.len, values.ptr, values.len, lens.ptr, lens.len);
        if (rc != c.KSTASH_OK) return failure(rc);
    }

    pub fn stats(self: *const Store) Stats {
        var counters: Stats = undefined;
        c.kstash_stats(self.handle, &counters);
        return counters;
    }
};
