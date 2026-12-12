"""Linux drivers/md/dm-log-writes.c v1. Input: a completed, nodiscard log."""
from dataclasses import dataclass
import random
import struct

MAGIC = 0x6a736677736872
FLUSH, FUA, DISCARD, MARK, META = 1, 2, 4, 8, 16
SUPER = struct.Struct('<QQQI')
HEADER = struct.Struct('<QQQQ')


@dataclass(frozen=True)
class Entry:
    flags: int
    mark: str
    source: int
    dest: int
    size: int


def parse(log, image_size):
    if len(log) < SUPER.size:
        raise ValueError('short superblock')
    magic, version, count, sector = SUPER.unpack_from(log)
    if magic != MAGIC or version != 1 or sector not in (512, 1024, 2048, 4096):
        raise ValueError('not a supported dm-log-writes v1 log')
    pos = sector
    entries = []
    for i in range(1, count + 1):
        if pos + sector > len(log):
            raise ValueError(f'entry {i}: missing header')
        start, n, flags, length = HEADER.unpack_from(log, pos)
        if flags & DISCARD:
            raise ValueError(f'entry {i}: discard on a nodiscard mount')
        if flags & ~(FLUSH | FUA | MARK | META):
            raise ValueError(f'entry {i}: unknown flags {flags:#x}')
        mark = ''
        if flags & MARK:
            if flags != MARK or n or not 0 < length <= sector - HEADER.size:
                raise ValueError(f'entry {i}: invalid mark')
            off = pos + HEADER.size
            mark = log[off:off + length].decode('ascii')
        elif length or (not n and not flags & FLUSH):
            raise ValueError(f'entry {i}: invalid write')
        pos += sector
        if pos + n * sector > len(log) or (n and (start + n) * sector > image_size):
            raise ValueError(f'entry {i}: write beyond log or disk')
        entries.append(Entry(flags, mark, pos, start * sector, n * sector))
        pos += n * sector
    # The target appends this mark when destroyed. Without it a full log
    # device could pass as a short run with a valid superblock.
    if not entries or entries[-1].mark != 'dm-log-writes-end':
        raise ValueError('incomplete log: no final kernel mark')
    return entries


def cuts(entries, seed, samples):
    """Prefix lengths in log order, not syscall order. Marks do not flush."""
    selected = {}
    writes = []
    for i, e in enumerate(entries, 1):
        if e.mark:
            selected[i] = e.mark
        if e.flags & (FLUSH | FUA):
            if e.flags & FLUSH and e.size:  # data-bearing PREFLUSH: also test before the data
                selected.setdefault(i - 1, 'preflush')
            selected[i] = 'flush/FUA'
        elif e.size:
            writes.append(i)
    choices = sorted(set(writes) - selected.keys())
    for i in random.Random(seed).sample(choices, min(samples, len(choices))):
        selected[i] = 'random'
    return sorted(selected.items())


def advance(image, log, entries):
    for e in entries:
        if e.size:
            image.seek(e.dest)
            image.write(log[e.source:e.source + e.size])
    image.flush()
