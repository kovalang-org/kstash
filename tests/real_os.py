#!/usr/bin/env python3
"""Real-OS suites over libkstash (DESIGN.md §16.5): crash, corrupt, race, fill.

    tests/real_os.py [suite ...]     # all four by default

Links kova-out/release/libkstash.a (KSTASH_OUT=<dir> points elsewhere) into tests/driver.c. Every store process
checks every hit against value(key) and exits 2 on a wrong read. A process killed by any signal the suite didn't
send (SIGBUS, SIGSEGV, SIGABRT, SIGALRM: a hang) is a crash. Puts may be dropped (a busy lock, the probe bound);
reads may miss; every hit is the value put. Exits non-zero unless every suite has 0 wrong reads,
0 crashes and 0 unexpected failures. Host limits: nice 10, at most 12 store processes at once, stores under
$TMPDIR (default /var/tmp) deleted at exit.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial
import json, os, random, shutil, signal, socket, struct, subprocess, sys, tempfile, threading, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.environ.get('KSTASH_OUT', os.path.join(ROOT, 'kova-out/release'))
SLOTS = threading.BoundedSemaphore(12)
WRAPPED = 'open,openat,ftruncate,fsync,pwrite,rename,unlink,mkdir,rmdir,flock'
MiB = 1 << 20
interrupted = 0


def interrupt(sig, _):
    # Never raise between spawning a child and registering it for cleanup.
    global interrupted
    interrupted = sig


def checkpoint():
    if interrupted:
        sys.exit(128 + interrupted)


@contextmanager
def workers(stop, *jobs):
    # Stop and join all producers before removing a store. Propagate thread errors.
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        tasks = [pool.submit(job) for job in jobs]
        try:
            yield tasks
        finally:
            stop.set()
        for task in tasks:
            task.result()


class Tally:
    def __init__(self):
        self.lock = threading.Lock()
        self.c = dict(runs=0, kills=0, wrong=0, crashes=0, failures=0, errors=0, gets=0, hits=0, busy=0)
        self.notes = []
        self.children = set()

    def require(self, ok, msg):
        if not ok:
            self.add(failures=1)
            self.note(msg)
        return ok

    def add(self, **kw):
        with self.lock:
            for k, v in kw.items():
                self.c[k] += v

    def note(self, msg):
        with self.lock:
            if len(self.notes) < 20:
                self.notes.append(msg)


class Proc:
    """One store process; holds one of the 12 slots until reaped."""

    def __init__(self, t, store, mib, mode, first, count, kill_at=None, reader=False):
        checkpoint()
        SLOTS.acquire()
        self.kill_at = kill_at
        self.t, self.killed = t, False
        args = [DRV, store, str(mib), mode, str(first), str(count)] + ([] if kill_at is None else [str(kill_at)])
        self.desc = ' '.join(args[2:]) + ' @' + os.path.basename(store)
        self.p = subprocess.Popen(args, stdin=subprocess.PIPE if reader else subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        with t.lock:
            t.children.add(self.p)

    def kill(self):
        if self.p.poll() is None:
            self.killed = True
            self.p.kill()

    def wait(self, allow_error=False):
        """'ok', 'killed', 'error' (allowed), or 'bad'; the JSON stats in self.stats."""
        t, self.stats = self.t, {}
        try:
            # communicate closes stdin (a reader stops at its next batch). Closing it first
            # makes Python 3.9's communicate try to flush a closed pipe.
            out, err = self.p.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.communicate()
            t.add(crashes=1)
            t.note(f'HANG {self.desc}')
            return 'bad'
        finally:
            with t.lock:
                t.children.remove(self.p)
            SLOTS.release()
            t.add(runs=1)
        rc = self.p.returncode
        if rc == 0:
            self.stats = json.loads(out)
            t.add(gets=self.stats['gets'], hits=self.stats['hits'], busy=self.stats['busy'])
            return 'ok'
        if rc == -signal.SIGKILL and (self.killed or (self.kill_at and len(out) == self.kill_at)):
            self.stats['points'] = out
            t.add(kills=1)
            return 'killed'
        if rc == 2:
            t.add(wrong=1)
            t.note(f'WRONG READ {self.desc}: {err.strip()}')
        elif rc < 0:
            t.add(crashes=1)
            t.note(f'CRASH {signal.Signals(-rc).name} {self.desc}: {err.strip()[-300:]}')
        elif allow_error and rc == 1 and err.strip() in ('put_many: -2', 'open: -2'):
            t.add(errors=1)
            return 'error'
        else:
            t.add(failures=1)
            t.note(f'FAILED rc={rc} {self.desc}: {err.strip()[-300:]}')
        return 'bad'


def run(t, store, mib, mode, first, count, *, kill_at=None, allow_error=False):
    p = Proc(t, store, mib, mode, first, count, kill_at)
    return p.wait(allow_error), p.stats


def manifest(store):
    try:
        path = f'{store}/v1/manifest'
        if not os.path.isfile(path):  # never let a FIFO hang the harness itself
            return None
        with open(path, 'rb') as f:
            b = f.read(65)
    except OSError:
        return None
    if len(b) != 64 or b[:8] != b'KSTASH\0\0':
        return None
    _, _, _, _, oldest, active, index_id, budget, _ = struct.unpack('<8sIIQQQQQQ', b)
    return dict(oldest=oldest, active=active, index_id=index_id, budget=budget)


def kstash_name(n):
    """A name of §2 other than write.lock and manifest: decimal u64, no leading zeros."""
    kind, _, num = n.partition('.')
    if n == 'manifest.tmp':
        return 'tmp', 0
    if kind in ('seg', 'index') and num.isdigit() and num == str(int(num)) and int(num) < 1 << 64:
        return kind, int(num)
    return None, 0


def swept(t, store, why):
    """I11 after a roll: of kstash's names (regular files only: anything else is foreign), only the window's
    segments, the manifest's index, the manifest and write.lock."""
    m = manifest(store)
    if m is None:
        t.add(failures=1)
        return t.note(f'NO MANIFEST after {why}')
    extra = []
    for e in os.scandir(f'{store}/v1'):
        kind, num = kstash_name(e.name)
        if e.is_file(follow_symlinks=False) and (
                kind == 'tmp' or kind == 'index' and num != m['index_id']
                or kind == 'seg' and not m['oldest'] <= num <= m['active']):
            extra.append(e.name)
    if extra:
        t.add(failures=1)
        t.note(f'NOT SWEPT after {why}: {sorted(extra)[:8]}')


def recovers(t, store, mib, first, why, allow_error=False):
    """A put after damage or a kill, then every one of its keys hits but those the put dropped (probe bound, I16).
    ~0.3 × B (but ≤ 1 MiB) of values: it rolls at least once at B ≤ 16 MiB, and its keys don't
    evict each other."""
    n = min(512 * mib, 2048)
    how, put = run(t, store, mib, 'put', first, n, allow_error=allow_error)
    if how != 'ok':
        return False
    how, got = run(t, store, mib, 'scan', first, n)
    if how != 'ok':
        return False
    if put['dropped']:
        t.note(f'{why}: the next put dropped {put["dropped"]} of {n} inserts')
    if not got['hits'] or put['busy'] or got['hits'] + put['dropped'] < n:
        t.add(failures=1)
        t.note(f'{why}: {n - got["hits"]} of {n} new keys miss, {put["dropped"]} dropped')
        return False
    if put['rolls']:
        swept(t, store, why)
    elif mib <= 16:
        t.require(False, f'{why}: no recovery roll')
    return True


# ---- crash: SIGKILL at every write-path step, at random steps and at random times ----

def crash(t, tmp):
    mib, n = 1, 1024  # B = 1 MiB, S = 64 KiB: a 1,024-key put rolls ~8 times and evicts
    seed = f'{tmp}/seed'
    for i in range(3):
        run(t, seed, mib, 'put', i * n, n)

    def setup(d, name):
        if name == 'fresh':
            return  # include mkdir of the store and v1
        shutil.copytree(seed, d)
        v1 = f'{d}/v1'
        if name == 'full':  # eviction, unlink, empty directory in the way of create
            os.mkdir(f'{v1}/manifest.tmp')
        elif name == 'noindex':  # rebuild from segments
            os.truncate(f'{v1}/index.{manifest(d)["index_id"]}', 100)
        elif name == 'garbage':  # wipe, create
            with open(f'{v1}/manifest', 'wb') as f:
                f.write(bytes(64))

    key, d, covered = 1 << 20, f'{tmp}/kill', set()
    for name in ('fresh', 'full', 'noindex', 'garbage'):
        setup(d, name)
        _, st = run(t, d, mib, 'put', key, n, kill_at=0)
        shutil.rmtree(d)
        points = st.get('points', '')
        t.require(points, f'{name}: no write-path calls')
        for step in range(1, len(points) + 1):
            setup(d, name)
            # Same keys on every replay: sizes and rebuild sampling depend on them.
            how, got = run(t, d, mib, 'put', key, n, kill_at=step)
            if t.require(how == 'killed' and got['points'] == points[:step],
                         f'{name}: missed kill at step {step} ({points[step-1]})'):
                covered.add(points[step-1])
            run(t, d, mib, 'scan', 0, 3 * n)
            run(t, d, mib, 'scan', key, n)
            recovers(t, d, mib, 2 << 20, f'{name} kill at step {step}')
            shutil.rmtree(d)
        t.note(f'{name}: {len(points)} targeted write-path calls ({points[:40]}…)')
    missing = set('MCGLAFWSRUD') - covered
    t.require(not missing, f'missing kill points: {sorted(missing)}')

    # Shared store: random kills beside a never-reopening reader, a reopening one and an edit-build loop.
    shared, rng, stop = f'{tmp}/shared', random.Random(19), threading.Event()
    run(t, shared, mib, 'put', 0, 3 * n)
    readers = [Proc(t, shared, mib, mode, 3 << 20, 200 * n, reader=True) for mode in ('reader', 'reopen')]

    def edits():
        i = 0
        while not stop.is_set():
            run(t, shared, mib, 'edit', (4 << 20) + 256 + i, 256)
            i += 1
    timed = 0
    with workers(stop, edits):
        for i in range(200):
            first = (3 << 20) + i * n
            if i % 2:
                run(t, shared, mib, 'put', first, n, kill_at=rng.randint(1, 120))
            else:
                p = Proc(t, shared, mib, 'put', first, n)
                time.sleep(rng.uniform(0.001, 0.06))
                p.kill()
                timed += p.wait() == 'killed'
    t.require(timed, 'no random-time kills landed')
    for r in readers:
        r.wait()
    run(t, shared, mib, 'scan', 3 << 20, 200 * n)
    recovers(t, shared, mib, 5 << 20, 'random kills')


# ---- corrupt: damage between runs; misses only, then new puts hit ----

def corrupt(t, tmp):
    mib, n = 4, 12288  # B = 4 MiB, S = 128 KiB: ~6 MiB put, so evicted, rolled, rebuilt
    base = f'{tmp}/base'
    for i in range(0, n, 2048):
        run(t, base, mib, 'put', i, 2048)
        if i == 6144:
            stale = open(f'{base}/v1/manifest', 'rb').read()

    def write(p, off, data):
        fd = os.open(p, os.O_WRONLY)
        os.pwrite(fd, data, off)
        os.close(fd)

    def files(v1, m, kind):
        if kind == 'index':
            return [f'{v1}/index.{m["index_id"]}']
        return [f'{v1}/seg.{g}' for g in range(m['oldest'], m['active'] + 1) if os.path.exists(f'{v1}/seg.{g}')]

    def flip(r, path, offset):
        with open(path, 'r+b') as f:
            byte = os.pread(f.fileno(), 1, offset)[0]
            os.pwrite(f.fileno(), bytes([byte ^ (1 << r.randrange(8))]), offset)

    def bytes_(r, v1, m, kind, count, size, fill=None):
        for _ in range(count):
            p = r.choice(files(v1, m, kind))
            sz = os.path.getsize(p)
            if sz >= size:  # slots and pages aligned
                offset = r.randrange(sz // size) * size
                if size == 1:
                    flip(r, p, offset)
                else:
                    write(p, offset, r.randbytes(size) if fill is None else fill)

    def idx_loc(r, v1, m):  # real fingerprints, random or past-EOF locations, live gens
        p = files(v1, m, 'index')[0]
        data = open(p, 'rb').read()
        for _ in range(5000):
            i = r.randrange(len(data) // 16)
            fp, loc = struct.unpack_from('<QQ', data, i * 16)
            if fp == 0:
                continue
            g = r.choice([m['active'], r.randrange(m['oldest'], m['active'] + 1), r.randrange(65536)]) & 0xffff
            off = r.choice([r.randrange(1 << 18), r.randrange(1 << 31)]) // 8
            ln = r.choice([loc & 0xfffff, r.randrange(1 << 20), 0xfffff])
            write(p, i * 16 + 8, struct.pack('<Q', (g << 48) | ((off & 0xfffffff) << 20) | ln))

    def shift(r, v1, m):  # stale bytes: one record region copied over another
        for _ in range(100):
            p = r.choice(files(v1, m, 'seg'))
            data = open(p, 'rb').read()
            if len(data) > 20000:
                a, b = r.randrange(len(data) - 16384) & ~7, r.randrange(len(data) - 16384) & ~7
                write(p, b, data[a:a + 16384])

    def swap(r, v1, m):
        segs = files(v1, m, 'seg')
        r.shuffle(segs)
        for a, b in zip(segs[::2], segs[1::2]):
            os.rename(a, f'{a}.x'); os.rename(b, a); os.rename(f'{a}.x', b)

    def at(name, make):  # replace a store name by something else; the original kept aside
        def damage(r, v1, m):
            p = f'{v1}/{name(m)}'
            if os.path.lexists(p):
                os.rename(p, f'{v1}/../aside')
            make(p, f'{v1}/../aside')
        return damage

    def link(p, aside):
        # Even a not-yet-created name (next index/segment or tmp) gets a real link.
        if not os.path.exists(aside):
            shutil.copyfile(f'{os.path.dirname(p)}/manifest', aside)
        os.symlink(aside, p)

    def unix_socket(p, _):
        # Bind a basename: a path including TMPDIR can exceed sockaddr_un.sun_path.
        cwd = os.getcwd()
        try:
            os.chdir(os.path.dirname(p))
            with socket.socket(socket.AF_UNIX) as s:
                s.bind(os.path.basename(p))
        finally:
            os.chdir(cwd)

    def nonempty(p, _):
        os.mkdir(p)
        open(f'{p}/x', 'w').close()

    names = {'manifest': lambda m: 'manifest', 'index': lambda m: f'index.{m["index_id"]}',
             'active': lambda m: f'seg.{m["active"]}', 'oldest': lambda m: f'seg.{m["oldest"]}',
             'next': lambda m: f'seg.{m["active"] + 1}', 'nextindex': lambda m: f'index.{m["index_id"] + 1}',
             'tmp': lambda m: 'manifest.tmp'}
    kinds = {'fifo': lambda p, _: os.mkfifo(p), 'dir': lambda p, _: os.mkdir(p),
             'link': link, 'socket': unix_socket,
             'dangling': lambda p, _: os.symlink('../missing', p),
             'loop': lambda p, _: os.symlink(os.path.basename(p), p)}
    modes = {
        'idx_flip': lambda r, v1, m: bytes_(r, v1, m, 'index', 2000, 1),
        'idx_zero': lambda r, v1, m: bytes_(r, v1, m, 'index', 2000, 16, bytes(16)),
        'idx_loc': idx_loc,
        'idx_ff_pages': lambda r, v1, m: bytes_(r, v1, m, 'index', 16, 4096, b'\xff' * 4096),
        'idx_garbage': lambda r, v1, m: write(files(v1, m, 'index')[0], 0,
                                              r.randbytes(os.path.getsize(files(v1, m, 'index')[0]))),
        'idx_truncate': lambda r, v1, m: os.truncate(files(v1, m, 'index')[0], r.randrange(70000)),
        'idx_extend': lambda r, v1, m: write(files(v1, m, 'index')[0],
                                             os.path.getsize(files(v1, m, 'index')[0]), r.randbytes(4096)),
        'seg_flip': lambda r, v1, m: bytes_(r, v1, m, 'seg', 5000, 1),
        'seg_zero_pages': lambda r, v1, m: bytes_(r, v1, m, 'seg', 100, 4096, bytes(4096)),
        'seg_garbage_pages': lambda r, v1, m: bytes_(r, v1, m, 'seg', 100, 4096),
        'seg_headers': lambda r, v1, m: [write(p, 0, r.randbytes(48)) for p in files(v1, m, 'seg')],
        'seg_shift': shift,
        'seg_swap': swap,
        'seg_truncate': lambda r, v1, m: [os.truncate(p, r.randrange(os.path.getsize(p) + 1))
                                          for p in files(v1, m, 'seg')],
        'seg_tail_garbage': lambda r, v1, m: [write(p, os.path.getsize(p), r.randbytes(r.randrange(1, 9000)))
                                              for p in files(v1, m, 'seg')],
        'seg_missing': lambda r, v1, m: [os.remove(p) for p in files(v1, m, 'seg') if r.random() < 0.5],
        'man_garbage': lambda r, v1, m: write(f'{v1}/manifest', 0, r.randbytes(64)),
        'man_flip': lambda r, v1, m: flip(r, f'{v1}/manifest', r.randrange(64)),
        'man_truncate': lambda r, v1, m: os.truncate(f'{v1}/manifest', r.randrange(64)),
        'man_extend': lambda r, v1, m: write(f'{v1}/manifest', 64, r.randbytes(r.randrange(1, 100))),
        'man_stale': lambda r, v1, m: write(f'{v1}/manifest', 0, stale),
        'man_missing': lambda r, v1, m: os.remove(f'{v1}/manifest'),
        'all_garbage': lambda r, v1, m: [write(f'{v1}/{x}', 0, r.randbytes(os.path.getsize(f'{v1}/{x}')))
                                         for x in os.listdir(v1)],
        'foreign_names': lambda r, v1, m: [open(f'{v1}/{x}', 'wb').write(r.randbytes(r.randrange(5000))) for x in (
            'seg.0', 'seg.01', f'seg.0{m["active"]}', 'seg.18446744073709551616', 'seg.-1', 'seg.', 'seg.1x',
            'index.0', f'index.{m["index_id"]}.bak', 'manifest.old', 'notes.txt', '.hidden',
            f'seg.{m["active"] + 1}', f'index.{m["index_id"] + 1}', 'manifest.tmp')] and nonempty(f'{v1}/sub', 0),
        'nonempty_dir_next': at(names['next'], nonempty),
        'nonempty_dir_index_next': at(names['nextindex'], nonempty),
        'fifo_lock': at(lambda m: 'write.lock', kinds['fifo']),
        'dir_lock': at(lambda m: 'write.lock', kinds['dir']),
        'link_lock': at(lambda m: 'write.lock', link),
        'v1_file': lambda r, v1, m: shutil.rmtree(v1) or open(v1, 'wb').write(r.randbytes(64)),
    }
    for kind, make in kinds.items():
        for name, f in names.items():
            modes[f'{kind}_{name}'] = at(f, make)
    # A store left unable to put through no fault of its own isn't a bug, but must not crash or read wrong:
    # a non-empty directory where the writer has to create a file, a lock that isn't a file, v1/ that isn't a
    # directory.
    stuck = {'nonempty_dir_next', 'nonempty_dir_index_next', 'fifo_lock', 'dir_lock', 'v1_file'}
    shrinks = {'idx_truncate', 'seg_truncate', 'man_truncate', 'v1_file'}  # out of contract under a live mapping
    randomised = {k for k in modes if k.startswith(('idx_', 'seg_', 'man_garbage', 'man_flip', 'man_truncate',
                                                    'man_extend', 'all_garbage', 'foreign'))}
    outcome = {}
    for mode, damage in modes.items():
        for seed in range(3 if mode in randomised else 1):
            d = f'{tmp}/case'
            shutil.copytree(base, d)
            v1 = f'{d}/v1'
            live = None if mode in shrinks else Proc(t, d, mib, 'reader', 0, n, reader=True)
            time.sleep(0.05)
            damage(random.Random(seed), v1, manifest(d))
            if mode.startswith('link_'):
                target = open(f'{d}/aside', 'rb').read()
            allow = mode in stuck
            # A reader's close can publish promotions and repair the damage. Open a fresh handle first.
            run(t, d, mib, 'scan', 0, n, allow_error=allow)
            if live:
                time.sleep(0.1)
                live.wait()
            run(t, d, mib, 'scan', 0, n, allow_error=allow)
            ok = recovers(t, d, mib, 1 << 20, f'damage {mode}', allow_error=allow)
            run(t, d, mib, 'scan', 0, n, allow_error=allow)
            if mode.startswith('link_'):
                t.require(open(f'{d}/aside', 'rb').read() == target, f'{mode}: modified link target')
            outcome[mode] = outcome.get(mode, '') + ('+' if ok else '-')
            shutil.rmtree(d)
    stuck_now = [f'{k}{v}' for k, v in outcome.items() if '-' in v]
    t.note(f'{len(modes)} modes, {sum(map(len, outcome.values()))} cases; new puts hit after all but: '
           + (' '.join(stuck_now) or 'none'))


# ---- race: 3 writers, 4 readers that never reopen, 4 that do, an edit-build loop; fill past budget ----

def growth(t, tmp):
    # Racing readers may miss but must verify every hit. No evictions or lost
    # records here: after each completed repair or growth all keys must hit.
    store, mib = f'{tmp}/growth', 1024

    def index():
        return f'{store}/v1/index.{manifest(store)["index_id"]}'

    def check(n, bits):
        t.require(os.stat(index()).st_size == ((1 << bits) + 128) * 16, f'wrong index size at {n}')
        _, st = run(t, store, mib, 'scan', 0, n)
        t.require(st.get('hits') == n, f'missing keys after growth at {n}')

    # Force scans on either side of the 2.5 × live entries rounding boundary.
    run(t, store, mib, 'put', 0, 26214)
    os.unlink(index())
    run(t, store, mib, 'put', 26214, 1)
    check(26215, 16)
    os.unlink(index())
    # Interrupt the next repair while writing its replacement, after grow (G)
    # but before sync. The retry must replace this unreferenced partial index.
    how, st = run(t, store, mib, 'put', 26215, 1, kill_at=128)
    t.require(how == 'killed' and 'G' in st['points'] and st['points'].endswith('W'),
              'missed kill during index growth')
    run(t, store, mib, 'scan', 0, 26215)
    run(t, store, mib, 'put', 26215, 1)
    check(26216, 17)

    readers = [Proc(t, store, mib, mode, 0, 72000, reader=True) for mode in ('reader', 'reopen')]
    run(t, store, mib, 'put', 26216, 72000 - 26216)
    for r in readers:
        r.wait()
        t.require(r.stats.get('hits'), 'reader saw no hits during growth')
    check(72000, 18)
    shutil.rmtree(store)


def race(t, tmp, secs=20):
    growth(t, tmp)
    for mib in (2, 16):  # S = 64 KiB, 512 KiB: many gens, evictions, rebuilds
        store, stop = f'{tmp}/race-{mib}', threading.Event()
        run(t, store, mib, 'put', 0, 2048)
        total = 1 << 18
        readers = [Proc(t, store, mib, ('reader', 'reopen')[i // 4], (i % 3) << 24, total, reader=True)
                   for i in range(8)]
        stats = {'payload': 0, 'rolls': 0, 'rebuilds': 0, 'evicted': 0}

        def writer(w):
            i = 0
            while not stop.is_set():
                how, st = run(t, store, mib, 'put', (w << 24) + i * 2048 % total, 2048)
                if how != 'ok':
                    return
                with t.lock:
                    for k in stats:
                        stats[k] += st[k]
                i += 1

        def edits():
            i = 0
            while not stop.is_set():
                run(t, store, mib, 'edit', (3 << 24) + 256 + i, 256)
                i += 1
        overlap = 0
        with workers(stop, edits, *(partial(writer, w) for w in range(3))):
            until = time.monotonic() + secs
            while time.monotonic() < until:
                checkpoint()
                if overlap < 12:
                    with t.lock:
                        overlap = max(overlap, sum(p.poll() is None for p in t.children))
                time.sleep(0.01)
        for i, r in enumerate(readers):
            if r.wait() == 'ok':
                t.require(r.stats['gets'] and (r.stats['opens'] == 1) == (i < 4), f'inactive reader: {r.desc}')
        t.require(overlap == 12 and stats['evicted'] and stats['rebuilds'], 'race lacked overlap or eviction/rebuild')
        t.note(f'B = {mib} MiB: K = {overlap}, written {stats["payload"] / (mib * MiB):.0f} × B, {stats["rolls"]} rolls, '
               f'{stats["evicted"]} evicted, {stats["rebuilds"]} rebuilds')
        for w in range(3):
            run(t, store, mib, 'scan', w << 24, total)
        recovers(t, store, mib, 5 << 24, f'race B = {mib} MiB')
        shutil.rmtree(store)


# ---- fill: 4 fillers write ≥ 4.7 × B; disk ≤ 1.1 × B excluding a rebuild's temporary second index ----

def disk(store):
    """Max of apparent and allocated bytes in v1/, with and without the temporary second index."""
    apparent = alloc = 0
    indexes = {}
    for e in os.scandir(f'{store}/v1'):
        try:
            st = e.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        apparent += st.st_size
        alloc += st.st_blocks * 512
        if e.name.startswith('index.'):
            indexes[e.name] = st
    size = max(apparent, alloc)
    if len(indexes) == 2:
        m = manifest(store)
        if m and f'index.{m["index_id"]}' in indexes:
            del indexes[f'index.{m["index_id"]}']
            extra = indexes.popitem()[1]
            return size, max(apparent - extra.st_size, alloc - extra.st_blocks * 512)
    return size, size


def fill(t, tmp):
    for mib in (8, 256):
        store, B, n = f'{tmp}/fill-{mib}', mib * MiB, 8192
        os.makedirs(f'{store}/v1')
        done, stop = 0, threading.Event()
        keys = [0] * 4
        costs = [[], []]

        def filler(w):
            nonlocal done
            while not stop.is_set():
                how, st = run(t, store, mib, 'put', (w << 26) + keys[w], n)
                if how != 'ok':
                    stop.set()
                    return
                with t.lock:
                    keys[w] += n
                    if st['written']:
                        costs[done >= B].append(st['locked_ns'] / st['written'])
                    done += st['payload']
                    # Bound retries even if every put returns BUSY or makes no progress.
                    if done >= 4.7 * B or sum(keys) * 512 >= 10 * B:
                        stop.set()

        start = time.monotonic()
        samples = peak = rebuild = 0
        with workers(stop, *(partial(filler, w) for w in range(4))) as tasks:
            while not all(task.done() for task in tasks):
                checkpoint()
                size, live = disk(store)
                peak = max(peak, live)
                if size != live:
                    rebuild = max(rebuild, size)
                samples += 1
                time.sleep(0.005)
        secs = time.monotonic() - start
        if not t.require(done >= 4.7 * B and all(costs), f'incomplete fill at {done / B:.2f} × B'):
            return
        rest, _ = disk(store)
        before, after = (sum(c) / len(c) for c in costs)
        t.note(f'B = {mib} MiB: {done / B:.2f} × B written in {secs:.1f} s; mean locked ns/key before/after B: '
               f'{before:.0f}/{after:.0f}; disk (max of apparent, allocated) over {samples} samples: '
               f'peak {peak / B:.3f} × B, {rebuild / B:.3f} × B mid-rebuild; at rest {rest / B:.3f} × B')
        t.require(max(peak, rest) <= 1.1 * B, f'OVER BUDGET: B = {mib} MiB, peak {max(peak, rest) / B:.3f} × B')
        swept(t, store, f'fill B = {mib} MiB')
        hits0 = t.c['hits']
        for w in range(4):
            run(t, store, mib, 'scan', w << 26, keys[w])
        t.note(f'B = {mib} MiB: {t.c["hits"] - hits0} of {sum(keys)} keys still hit after the fill')
        recovers(t, store, mib, 5 << 26, f'fill B = {mib} MiB')
        t.require(disk(store)[0] <= 1.1 * B, f'OVER BUDGET after verification at B = {mib} MiB')
        shutil.rmtree(store)


SUITES = {'crash': crash, 'corrupt': corrupt, 'race': race, 'fill': fill}


def build_driver(path):
    cc = ['cc', '-O2', '-Wall', '-Wextra', '-Werror']
    kill = f'{ROOT}/tests/kill.c'
    if sys.platform == 'darwin':
        hooks = [f'{path}.dylib']
        subprocess.run([*cc, '-dynamiclib', kill, '-o', *hooks], check=True)
    else:
        hooks = [kill, f'-Wl,--wrap={WRAPPED.replace(",", ",--wrap=")}']
    subprocess.run([*cc, f'-I{OUT}', f'{ROOT}/tests/driver.c', *hooks, f'{OUT}/libkstash.a',
                    '-lm', '-pthread', '-o', path], check=True)


def main():
    global DRV
    names = sys.argv[1:] or list(SUITES)
    if any(n not in SUITES for n in names):
        sys.exit(__doc__)
    os.nice(10)
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGINT, interrupt)
    tmp = tempfile.mkdtemp(prefix='kstash-real-os.', dir=os.environ.get('TMPDIR') or '/var/tmp')
    bad = False
    try:
        DRV = f'{tmp}/driver'
        build_driver(DRV)
        for name in names:
            t, start = Tally(), time.monotonic()
            try:
                SUITES[name](t, tmp)
                checkpoint()
            finally:
                for p in t.children:  # interrupted with readers still running
                    p.kill()
                    p.wait()
            c = t.c
            print(f'{name}: {time.monotonic() - start:.1f} s, {c["runs"]} runs, {c["kills"]} kills, '
                  f'{c["wrong"]} wrong reads, {c["crashes"]} crashes, {c["failures"]} failures, '
                  f'{c["errors"]} allowed errors, {c["gets"]} gets, {c["hits"]} hits verified, '
                  f'{c["busy"]} busy puts', flush=True)
            for msg in t.notes:
                print('  ' + msg)
            bad |= bool(c['wrong'] or c['crashes'] or c['failures'])
    finally:
        shutil.rmtree(tmp)
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
