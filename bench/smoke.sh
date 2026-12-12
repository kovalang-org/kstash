#!/usr/bin/env bash
# Run after tools/kova build --release. Both link modes write a new store and reopen the other's.
set -eu
cd "$(dirname "$0")"
k=$(realpath "${KSTASH_OUT:-../kova-out/release}")
tmp=$(mktemp -d /var/tmp/kstash-smoke.XXXXXX)
trap 'rm -rf "$tmp"' EXIT
cc=${CC:-cc}
"$cc" -std=c11 -Wall -Wextra -Werror -I"$k" smoke.c "$k/libkstash.a" -lm -o "$tmp/static"
"$cc" -std=c11 -Wall -Wextra -Werror -I"$k" smoke.c -L"$k" -l:libkstash.so -Wl,-rpath,"$k" -o "$tmp/shared"
"$tmp/static" "$tmp/a" fresh
"$tmp/shared" "$tmp/a" reopen
"$tmp/shared" "$tmp/b" fresh
"$tmp/static" "$tmp/b" reopen
