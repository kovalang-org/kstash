// Reopen the C example's store, then publish and check another key.
const std = @import("std");
const ks = @import("kstash.zig");
const expect = std.testing.expect;

fn key(input: []const u8) ks.Key {
    var digest: ks.Key = undefined;
    std.crypto.hash.sha2.Sha256.hash(input, &digest, .{});
    return digest;
}

pub fn main(init: std.process.Init) !void {
    const args = try init.minimal.args.toSlice(init.arena.allocator());
    const keys = [_]ks.Key{ key("upper-v1:"), key("upper-v1:a\x00b"), key("upper-v1:hello") };
    var out: [8]u8 = undefined;
    var lens: [3]u32 = undefined;
    try std.testing.expectError(error.InvalidArgument, ks.Store.open(args[1], .{ .budget = 1 }));
    {
        var store = try ks.Store.open(args[1], .{});
        defer store.close();
        try std.testing.expectError(error.InvalidArgument, store.getMany(&keys, &out, lens[0..2]));
        try expect(try store.getMany(&keys, out[0..4], &lens) == 2);
        try expect(lens[0] == 0 and lens[1] == ks.miss);
        try expect(try store.getMany(keys[2..], &out, &lens) == 1);
        try expect(lens[0] == 5 and std.mem.eql(u8, out[0..5], "HELLO"));
        try std.testing.expectError(error.InvalidArgument, store.putMany(keys[1..2], "A\x00B", &.{2}));
        try store.putMany(keys[1..2], "A\x00B", &.{3});
        try expect(store.stats().written == 1);
    }
    var store = try ks.Store.open(args[1], .{});
    defer store.close();
    try expect(try store.getMany(&keys, &out, &lens) == 3);
    try expect(std.mem.eql(u32, &lens, &.{ 0, 3, 5 }));
    try expect(std.mem.eql(u8, &out, "A\x00BHELLO"));
}
