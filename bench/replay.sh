#!/usr/bin/env bash
# Run after tools/kova build --release. Use a new process and store for every row.
set -eu
cd "$(dirname "$0")"
k=$(realpath "${KSTASH_OUT:-../kova-out/release}")
tmp=$(mktemp -d "${TMPDIR:-/var/tmp}/kstash-replay.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
"${CC:-cc}" -O2 -std=c11 -Wall -Wextra -Werror -I"$k" replay.c "$k/libkstash.a" -lm -o "$tmp/replay"
echo 'records mode calls bytes cpu_us cpu_us/rec wait_us/rec held_us/rec'
for n in 419 1801 3327 9518; do
    for mode in fresh append; do
        "$tmp/replay" "$tmp/$n-$mode" "$n" "$mode"
    done
done
