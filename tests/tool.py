#!/usr/bin/env python3
"""Run after building the CLI. Removal must leave the current, busy and foreign data intact."""
import fcntl
import mmap
import os
from pathlib import Path
import subprocess
import tempfile

TOOL = Path(os.environ.get('KSTASH_OUT', Path(__file__).resolve().parents[1] / 'kova-out/release')) / 'kstash'


def run(*args, refuse=False):
    p = subprocess.run([TOOL, *args], capture_output=True, text=True, timeout=5)
    assert p.returncode == (1 if refuse else 0), (args, p.returncode, p.stderr)
    return p.stdout.splitlines()


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp).resolve()
    current, other = root / 'v1', root / 'v2'
    assert subprocess.run([TOOL, 'remove', root], capture_output=True).returncode == 2
    run('list', root / 'absent', refuse=True)
    assert not (root / 'absent').exists()
    other.mkdir()
    (other / 'seg.1').write_bytes(b'cached')
    (other / 'index.1').write_bytes(b'index')
    assert run('list', root) == ['v2 segments=1 indexes=1 bytes=11 foreign=0']
    assert not current.exists() and not (other / 'write.lock').exists()
    if Path('/dev/full').exists():
        with open('/dev/full', 'wb') as full:
            assert subprocess.run([TOOL, 'list', root], stdout=full, stderr=subprocess.PIPE).returncode == 1

    alias = root / 'alias'
    alias.symlink_to(root)
    for path in (alias, f'{alias}/', alias / 'v2' / '..'):
        run('remove', path, 'v2', refuse=True)
    (other / 'manifest').mkdir()
    run('remove', root, 'v2', refuse=True)
    assert not (other / 'write.lock').exists()
    (other / 'manifest').rmdir()

    current.mkdir()
    (current / 'manifest').write_bytes(b'keep')
    (root / 'v02').mkdir()
    (root / 'v3').symlink_to(current)
    (root / 'v4').touch()
    assert sorted(run('list', root)) == ['v1 current segments=0 indexes=0 bytes=4 foreign=0',
                                         'v2 segments=1 indexes=1 bytes=11 foreign=0']
    for name in ('v1', 'v01', 'v02', 'v3', 'v4', 'v4294967296', 'v2/../v1', 'v2/', '.', ''):
        run('remove', root, name, refuse=True)
    assert (current / 'manifest').read_bytes() == b'keep'

    # A current writer can be locking a file through a damaged lock name.
    (current / 'write.lock').symlink_to(other / 'seg.1')
    with (current / 'write.lock').open('r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        run('remove', root, 'v2', refuse=True)
        assert os.path.samestat(os.fstat(lock.fileno()), (current / 'write.lock').stat())
    (current / 'write.lock').unlink()
    os.link(current / 'manifest', other / 'manifest')
    run('remove', root, 'v2', refuse=True)
    (other / 'manifest').unlink()
    (other / 'write.lock').write_bytes(b'not a cache lock')
    run('remove', root, 'v2', refuse=True)
    assert (other / 'write.lock').read_bytes() == b'not a cache lock'
    with (other / 'write.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        run('remove', root, 'v2', refuse=True)
        assert os.path.samestat(os.fstat(lock.fileno()), (other / 'write.lock').stat())
    for name in ('notes', 'seg.01', 'index.18446744073709551616'):
        (other / name).touch()
        assert 'v2 segments=1 indexes=1 bytes=11 foreign=1' in run('list', root)
        run('remove', root, 'v2', refuse=True)
        (other / name).unlink()
    for name in ('manifest', 'write.lock'):
        (other / name).unlink(missing_ok=True)
        (other / name).symlink_to(current / 'manifest')
        run('remove', root, 'v2', refuse=True)
        (other / name).unlink()
    os.mkfifo(other / 'write.lock')
    run('remove', root, 'v2', refuse=True)
    (other / 'write.lock').unlink()
    assert (other / 'index.1').read_bytes() == b'index'
    (other / 'write.lock').touch()
    (other / 'manifest').touch()
    (other / 'manifest.tmp').touch()
    with (other / 'seg.1').open('rb') as seg, mmap.mmap(seg.fileno(), 0, access=mmap.ACCESS_READ) as view:
        run('remove', root, 'v2')
        assert view[:] == b'cached'
    assert not other.exists() and (current / 'manifest').read_bytes() == b'keep'

    other.mkdir()
    run('remove', root, 'v2')
    assert not other.exists()
    other.mkdir()
    current.rename(root / 'saved')
    for target in (other, 'v2/../saved'):
        current.symlink_to(target)
        run('remove', root, 'v2', refuse=True)
        assert other.is_dir() and current.is_dir()
        current.unlink()
