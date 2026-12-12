#!/usr/bin/env bash
# Builds bench/build/bench: bench.zig + the system libsqlite3 + LMDB 0.9.36 + libmdbx 0.14.4 (fetched once into
# bench/build/ and checked on every run: LMDB's git tag against its pinned commit, libmdbx's release tarball against
# its pinned sha256) + libkstash.a if `tools/kova build --release` has written it (else a stub: the kstash backend
# refuses to open). KSTASH_OUT=<dir with libkstash.a and kstash.h> overrides where to look.
set -eu
K=$(realpath -m "${KSTASH_OUT:-$(dirname "$0")/../kova-out/release}")
cd "$(dirname "$0")"
B=build
mkdir -p $B

LMDB_TAG=LMDB_0.9.36 LMDB_COMMIT=028f61b6832032174f893484719ed4848d8d60db
if [ "$(git -C $B/lmdb rev-parse HEAD 2>/dev/null)" != $LMDB_COMMIT ]; then
  rm -rf $B/lmdb $B/mdb.o $B/midl.o
  git clone -q -c advice.detachedHead=false --depth 1 --branch $LMDB_TAG https://github.com/LMDB/lmdb.git $B/lmdb \
    2> >(grep -v 'is not a commit' >&2) # an annotated tag: git warns, then checks out its commit
  [ "$(git -C $B/lmdb rev-parse HEAD)" = $LMDB_COMMIT ] || { echo "$LMDB_TAG is not $LMDB_COMMIT" >&2; exit 1; }
fi
if [ ! -f $B/mdb.o ] || [ ! -f $B/midl.o ]; then
  L=$B/lmdb/libraries/liblmdb
  zig cc -O2 -DNDEBUG -c $L/mdb.c -o $B/mdb.o
  zig cc -O2 -DNDEBUG -c $L/midl.c -o $B/midl.o
fi

# libmdbx's amalgamated release (its git tree needs its own build to generate the sources).
MDBX_URL=https://libmdbx.dqdkfa.ru/release/libmdbx-amalgamated-0.14.4.tar.xz
MDBX_SHA=0dd6bf6048d5d208bc20d325cf93c8f88beda95802e9e3aa7958346611c36922
if ! echo "$MDBX_SHA  $B/mdbx.tar.xz" | sha256sum -c --quiet 2>/dev/null; then
  rm -rf $B/mdbx.tar.xz $B/mdbx $B/mdbx.o
  curl -sSfL -o $B/mdbx.tar.xz.part $MDBX_URL
  echo "$MDBX_SHA  $B/mdbx.tar.xz.part" | sha256sum -c --quiet
  mv $B/mdbx.tar.xz.part $B/mdbx.tar.xz
fi
if [ ! -f $B/mdbx.o ]; then
  rm -rf $B/mdbx && mkdir $B/mdbx && tar -xJf $B/mdbx.tar.xz -C $B/mdbx
  zig cc -O2 -DNDEBUG -DMDBX_BUILD_TIMESTAMP='"unknown"' -DMDBX_BUILD_FLAGS='"-O2"' -DMDBX_BUILD_COMPILER='"zig-cc"' \
    -DMDBX_BUILD_TARGET='"x86_64-linux"' -c $B/mdbx/mdbx.c -o $B/mdbx.o
fi

if [ -f "$K/libkstash.a" ] && [ -f "$K/kstash.h" ]; then
  zig translate-c -lc "$K/kstash.h" > $B/kstash_c.zig
  kstash=(-Mkstash_c=$B/kstash_c.zig "$K/libkstash.a")
  echo "kstash: $K/libkstash.a"
else
  kstash=(-Mkstash_c=kstash_stub.zig)
  echo "kstash: stub (no $K/libkstash.a)"
fi
zig build-exe -O ReleaseFast --dep kstash_c -Mroot=bench.zig "${kstash[@]}" -lc -lsqlite3 \
  $B/mdb.o $B/midl.o $B/mdbx.o --name bench -femit-bin=$B/bench
