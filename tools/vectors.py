#!/usr/bin/env python3
"""Reference test vectors for kstash's checksums and formats.

Written from DESIGN.md's text alone (§3 Slot and Manifest, §5 Size, §7 Limits, §8 Checksum), not from the Kova
code, so the hard-coded vectors in src/core/*.test.kova are an independent check of it. Run it to print them:

    python3 tools/vectors.py

Inputs are built by `pattern(n, seed)`, which the Kova tests reproduce byte for byte. After any change here or to
the spec it follows, regenerate and diff the Kova tables against this output.
"""

import struct

M64 = (1 << 64) - 1
P1 = 0x9E3779B97F4A7C15
P2 = 0xC2B2AE3D27D4EB4F
P3 = 0x165667B19E3779F9


def pattern(n, seed):
    """n bytes: byte i = (i * 167 + (i >> 8) * 13 + seed) mod 256."""
    return bytes((i * 167 + (i >> 8) * 13 + seed) & 0xFF for i in range(n))


def rotl(x, r):
    return ((x << r) | (x >> (64 - r))) & M64


def _crc32c_table():
    table = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0x82F63B78 if c & 1 else c >> 1
        table.append(c)
    return table


CRC_TABLE = _crc32c_table()


def crc32c(m):
    """CRC-32C (Castagnoli): reflected polynomial 0x82F63B78, init and final xor 0xFFFFFFFF."""
    c = 0xFFFFFFFF
    for b in m:
        c = CRC_TABLE[(c ^ b) & 0xFF] ^ (c >> 8)
    return c ^ 0xFFFFFFFF


def mix32(m):
    """DESIGN.md §8."""
    n = len(m)
    padded = m + bytes(-n % 8)
    words = [struct.unpack_from("<Q", padded, i)[0] for i in range(0, len(padded), 8)]
    a, b, c, d = P1, P2, P1 ^ P2, P3

    def lane(x, w):
        return rotl(((x ^ w) * P1) & M64, 31)

    # A "full 32-byte block" holds 32 bytes of m; the zero-padded last word never completes one.
    full = n // 32 * 4
    for i in range(0, full, 4):
        a = lane(a, words[i])
        b = lane(b, words[i + 1])
        c = lane(c, words[i + 2])
        d = lane(d, words[i + 3])
    for w in words[full:]:
        a = lane(a, w)
    h = (rotl(a, 1) + rotl(b, 7) + rotl(c, 12) + rotl(d, 18) + n) & M64
    h = ((h ^ (h >> 33)) * P2) & M64
    h = ((h ^ (h >> 29)) * P1) & M64
    h = h ^ (h >> 32)
    return h & 0xFFFFFFFF


def check64(m):
    """A record's `check` (§3): crc32c low 32, mix32 high 32."""
    return crc32c(m) | mix32(m) << 32


def fmix64(k):
    """MurmurHash3's 64-bit finaliser."""
    k ^= k >> 33
    k = (k * 0xFF51AFD7ED558CCD) & M64
    k ^= k >> 33
    k = (k * 0xC4CEB9FE1A85EC53) & M64
    k ^= k >> 33
    return k


def fingerprint(key):
    """§3 Slot: chained fmix64 over the key's four little-endian words, 0 mapped to 1."""
    w = struct.unpack("<4Q", key)
    h = fmix64(w[0])
    for x in w[1:]:
        h = fmix64(h ^ x)
    return h or 1


def manifest(log2_slots, epoch, oldest, active, index_id, budget):
    """§3 Manifest: 64 bytes."""
    body = b"KSTASH\0\0" + struct.pack("<IIQQQQQ", 1, log2_slots, epoch, oldest, active, index_id, budget)
    assert len(body) == 56
    return body + struct.pack("<Q", check64(body))


def record_size(length):
    """§3 Record: 48-byte header + value, padded to a multiple of 8."""
    return (48 + length + 7) // 8 * 8


def segment_size(budget):
    """§7: clamp(pow2 <= B / 32, 64 KiB, 64 MiB)."""
    q = budget // 32
    s = 1 << (q.bit_length() - 1) if q else 0
    return min(max(s, 64 << 10), 64 << 20)


def max_log2_slots(budget):
    """§5: cap = the largest power of two with 16 * nslots <= min(B / 8, 256 MiB)."""
    limit = min(budget // 8, 256 << 20) // 16
    return limit.bit_length() - 1


def initial_log2_slots(budget):
    """§5: at creation, the power of two >= ceil(2 * B / 1 KiB), clamped to [2^10, cap]."""
    need = -(-2 * budget // 1024)
    k = (need - 1).bit_length() if need > 1 else 0
    return min(max(k, 10), max_log2_slots(budget))


def log2_slots_for(entries, budget):
    """§5: the power of two >= 2.5 * entries, clamped to [2^10, cap]."""
    need = (entries * 5 + 1) // 2  # ceil(2.5 * entries)
    k = (need - 1).bit_length() if need > 1 else 0
    return min(max(k, 10), max_log2_slots(budget))


def resolve(oldest, active, gen16):
    """§4: g = oldest + ((gen16 - oldest) mod 2^16), live only if g <= active."""
    g = oldest + ((gen16 - oldest) & 0xFFFF)
    return g if g <= active else None


def selftest():
    assert crc32c(b"123456789") == 0xE3069283  # the standard CRC-32C check value
    assert crc32c(b"") == 0
    assert fmix64(0) == 0
    assert fingerprint(bytes(32)) == 1
    assert record_size(0) == 48 and record_size(1) == 56 and record_size(8) == 56
    assert segment_size(1 << 20) == 64 << 10 and segment_size(64 << 30) == 64 << 20
    assert max_log2_slots(1 << 20) == 13 and max_log2_slots(64 << 30) == 24
    assert resolve(70000, 70010, 70005 & 0xFFFF) == 70005


# `rest` lengths after a 32-byte head (a key, or a manifest's first block): every tail shape around 0, 1 and 2
# full blocks, a typical value, and the largest.
MIX_RESTS = [0, 1, 7, 8, 9, 24, 31, 32, 33, 40, 63, 64, 65, 100, 423, 4096, 1048575]

BUDGETS = sorted({b for k in range(20, 37) for b in ((1 << k) - 1, 1 << k, (1 << k) + 1, 3 << (k - 1))
                  if (1 << 20) <= b <= (64 << 30)} | {(1 << 20) + 1024, 1025 << 10, 1027 << 10}
                 # one KiB past a power of two: where rounding 2 * B / 1 KiB through 2.5x entries loses a power of two
                 | {(4 << 20) + 1024, (64 << 20) + 1024, (1 << 30) + 1024})

LOG2_FOR = [(0, 1 << 20), (1, 1 << 20), (409, 1 << 20), (410, 1 << 20), (819, 1 << 20), (820, 1 << 20),
            (1000, 1 << 20), (3276, 1 << 30), (3277, 1 << 30), (3278, 1 << 30), (6710886, 2 << 30),
            (6710887, 2 << 30), (6710886, (2 << 30) - 1), (1 << 40, 64 << 30)]


def main():
    """Prints the vectors as Kova literals for the tests' tables."""
    selftest()
    print("// fmix64: FmixCase{ k, want }")
    for k in [0, 1, 2, 0x8000000000000000, M64, P1, 0x0123456789ABCDEF]:
        print(f"    FmixCase{{ k: 0x{k:016x}, want: 0x{fmix64(k):016x} }},")
    print("// fingerprint of pattern(32, seed): FpCase{ seed, want }")
    for seed in range(8):
        print(f"    FpCase{{ seed: {seed}, want: 0x{fingerprint(pattern(32, seed)):016x} }},")
    print(f"// fingerprint all-zero key = {fingerprint(bytes(32))}; all-0xff key = 0x{fingerprint(bytes([255]) * 32):016x}")
    print("// m = pattern(32 + rest, 5): MixCase{ rest, crc, mix }")
    for n in MIX_RESTS:
        m = pattern(32 + n, 5)
        print(f"    MixCase{{ rest: {n}, crc: 0x{crc32c(m):08x}, mix: 0x{mix32(m):08x} }},")
    print("// record: key = pattern(32, 9), value = pattern(n, 200): RecordCase{ len, check }")
    for n in [0, 1, 13, 423, 4096]:
        print(f"    RecordCase{{ len: {n}, check: 0x{check64(pattern(32, 9) + pattern(n, 200)):016x} }},")
    print("// Manifest.encode: Manifest{ ... } -> 64 bytes (hex)")
    cases = [
        (10, 0, 1, 1, 1, 1 << 20),
        (13, 0x0123456789ABCDEF, 5, 9, 2, 256 << 20),
        (24, M64, 70000, 86383, 77, 64 << 30),
    ]
    for c in cases:
        print(f"    {c}: \"{manifest(*c).hex()}\",")
    print("// sizes: SizeCase{ budget, segment, max_log2, initial_log2 }")
    for b in BUDGETS:
        print(f"    SizeCase{{ budget: {b}, segment: {segment_size(b)}, max_log2: {max_log2_slots(b)}, "
              f"initial_log2: {initial_log2_slots(b)} }},")
    print("// log2_slots_for: SlotsCase{ entries, budget, want }")
    for e, b in LOG2_FOR:
        print(f"    SlotsCase{{ entries: {e}, budget: {b}, want: {log2_slots_for(e, b)} }},")


if __name__ == "__main__":
    main()
