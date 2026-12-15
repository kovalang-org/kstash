#!/usr/bin/env bash
# Run after tools/kova build --release. The Kova example and the Zig binding read the C example's entries too.
set -euo pipefail
cd "$(dirname "$0")/.."
k=${KSTASH_OUT:-kova-out/release}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
"${CC:-cc}" -std=c11 -Wall -Wextra -Werror -I"$k" examples/c/main.c "$k/libkstash.a" -lm -o "$tmp/example"
"$tmp/example" "$tmp/store" > "$tmp/cold"
"$tmp/example" "$tmp/store" > "$tmp/warm"
grep -Fx 'hits=0 misses=2' "$tmp/cold"
grep -Fx 'hits=2 misses=0' "$tmp/warm"
tools/kova build --release --out-dir="$tmp/kova" examples/kova > /dev/null
"$tmp/kova/kstash_example" "$tmp/store" | grep -Fx 'hits=2 misses=0'
"$tmp/kova/kstash_example" "$tmp/kova-store" | grep -Fx 'hits=0 misses=2'
"$tmp/kova/kstash_example" "$tmp/kova-store" | grep -Fx 'hits=2 misses=0'
zig translate-c -lc "$k/kstash.h" > "$tmp/kstash_c.zig"
zig build-exe --dep kstash_c -Mroot=examples/zig/test.zig -Mkstash_c="$tmp/kstash_c.zig" \
    "$k/libkstash.a" -lc -lm -femit-bin="$tmp/zig-test"
"$tmp/zig-test" "$tmp/store"
