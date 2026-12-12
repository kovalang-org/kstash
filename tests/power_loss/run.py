#!/usr/bin/env python3
"""Record and replay a Linux dm-log-writes run. See README.md for requirements."""
import argparse
from contextlib import contextmanager
import fcntl
import mmap
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time

import replay
from worker import STAGES

MiB = 1 << 20
WORKER = Path(__file__).with_name('worker.py').resolve()
interrupted = 0


def interrupt(sig, _):
    # Do not raise between acquiring a loop/target/mount and registering cleanup.
    global interrupted
    interrupted = sig


def check_device(dev, attribute, expected):
    # Check the kernel's identity for the actual device node, not just its spelling.
    info = Path(dev).stat()
    sysfs = Path(f'/sys/dev/block/{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}')
    if not stat.S_ISBLK(info.st_mode) or (sysfs / attribute).read_text().rstrip('\n') != str(expected):
        raise RuntimeError(f'{dev} is not our device')


class Run:
    def __init__(self, args, tmp, log):
        self.args, self.tmp, self.log = args, tmp, log
        self.uid = int(os.environ.get('SUDO_UID', os.getuid()))
        self.gid = int(os.environ.get('SUDO_GID', os.getgid()))
        self.mnt = tmp / 'mnt'
        self.name = tmp.name
        self.size = (512 if args.fs == 'xfs' else 128) * MiB
        self.checked = self.wrong = self.failures = 0

    def report(self, message):
        print(message, flush=True)
        if self.log:
            print(message, file=self.log, flush=True)

    def cmd(self, *args, cleanup=False):
        if interrupted and not cleanup:
            raise InterruptedError(f'signal {interrupted}')
        command = list(map(str, args))
        try:
            print('+', shlex.join(command), file=self.log, flush=True)
        except OSError:  # ENOSPC must never prevent teardown.
            if not cleanup:
                raise
        if self.args.dry_run:
            return ''
        # No fallible logging between a successful acquisition and its cleanup guard.
        capture = command[:2] == ['losetup', '--find']
        p = subprocess.run(command, check=True, start_new_session=True, text=True,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if capture else self.log,
                           stderr=self.log, env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C'})
        if capture:
            return p.stdout.strip()

    def worker(self, stage):
        self.cmd('setpriv', '--no-new-privs', f'--reuid={self.uid}', f'--regid={self.gid}', '--init-groups', '--reset-env',
                 sys.executable, '-B', WORKER, self.tmp, stage)

    @contextmanager
    def loop(self, file):
        dev = self.cmd('losetup', '--find', '--show', file)
        if self.args.dry_run:
            dev = f'/dev/loop-{file.name}'
            self.cmd('losetup', '--detach', dev, cleanup=True)
            yield dev
            return
        if not re.fullmatch(r'/dev/loop[0-9]+', dev):
            raise RuntimeError(f'unexpected losetup output: {dev!r}')
        try:
            check_device(dev, 'loop/backing_file', file)
            pin = open(dev, 'rb', buffering=0)
        except OSError:  # Setup I/O failure, not an identity mismatch.
            self.cmd('losetup', '--detach', dev, cleanup=True)
            raise
        with pin:
            # Detach while pinned arms kernel autoclear on last close, even
            # if the process dies during the workload.
            try:
                self.cmd('losetup', '--detach', dev, cleanup=True)
            except (OSError, subprocess.CalledProcessError):
                fcntl.ioctl(pin, 0x4C01)  # LOOP_CLR_FD if the helper failed
                raise
            yield dev

    @contextmanager
    def mounted(self, dev):
        mounted = False
        try:
            self.cmd('mount', '-inw', '-t', self.args.fs, '-o', 'nodev,nosuid,noexec,nodiscard', dev, self.mnt)
            mounted = True
            # Also on recovery: loss before the original chown is legitimate.
            self.cmd('chown', f'{self.uid}:{self.gid}', self.mnt)
            yield
        finally:
            # mount can fail *after* the kernel installed the mount.
            if mounted or self.mnt.is_mount():
                try:
                    self.cmd('umount', '-in', self.mnt, cleanup=True)
                except (OSError, subprocess.CalledProcessError):
                    self.cmd('umount', '-in', '--lazy', self.mnt, cleanup=True)
                    raise

    def copy(self, src, dest):
        self.cmd('cp', '--reflink=auto', '--sparse=always', '--remove-destination', src, dest)

    def record(self):
        base, data, log = (self.tmp / n for n in ('base', 'data', 'log'))
        for module in ('loop', 'dm-log-writes'):
            if not Path('/sys/module', module.replace('-', '_')).exists():
                self.cmd('modprobe', module)
        self.cmd('truncate', '-s', self.size, base)
        self.cmd(f'mkfs.{self.args.fs}', '-F' if self.args.fs == 'ext4' else '-f', base)
        self.copy(base, data)
        self.cmd('truncate', '-s', 256 * MiB, log)
        with self.loop(data) as disk, self.loop(log) as journal:
            table = f'0 {self.size // 512} log-writes {disk} {journal}'
            dev = f'/dev/mapper/{self.name}'
            uuid = 'KSTASH-' + secrets.token_hex(16)
            try:
                self.cmd('dmsetup', 'create', self.name, '--uuid', uuid, '--table', table)
                if not self.args.dry_run:
                    check_device(dev, 'dm/uuid', uuid)
                with self.mounted(dev):
                    # The private mount pins the target. Arm last-close removal
                    # during the writers, then return to synchronous teardown
                    # so the kernel's final log mark is on disk before replay.
                    self.cmd('dmsetup', 'remove', '--deferred', '--uuid', uuid)
                    try:
                        self.cmd('dmsetup', 'message', self.name, 0, 'mark mounted')
                        for stage in STAGES:
                            self.worker(stage)
                            self.cmd('dmsetup', 'message', self.name, 0, f'mark {stage}')
                    finally:
                        self.cmd('dmsetup', 'message', self.name, 0, '@cancel_deferred_remove', cleanup=True)
                # fsync the raw device too: send any outstanding writes through
                # a final FLUSH before the target drains its queues on removal.
                self.cmd('sync', dev)
                self.cmd('dmsetup', 'message', self.name, 0, 'mark unmounted')
                self.cmd('dmsetup', 'status', self.name)
            finally:
                # Even a partial create can leave a target. Never remove a
                # pre-existing namesake; target only this run's random UUID.
                try:
                    self.cmd('dmsetup', 'remove', '--retry', '--uuid', uuid, cleanup=True)
                except (OSError, subprocess.CalledProcessError):
                    self.cmd('dmsetup', 'remove', '--deferred', '--uuid', uuid, cleanup=True)
                    raise

    def check(self, image):
        # Journal recovery and our verification puts must not reach the next prefix.
        scratch = self.tmp / 'scratch'
        self.copy(image, scratch)
        with self.loop(scratch) as dev, self.mounted(dev):
            try:
                self.worker('verify')
            except subprocess.CalledProcessError as error:
                self.wrong += error.returncode == 2
                self.failures += 1
                self.report(f'FAIL: {error}')
            self.checked += 1

    def plan(self, entries):
        marks = [e.mark for e in entries if e.mark]
        if marks != ['mounted', *STAGES, 'unmounted', 'dm-log-writes-end']:
            raise ValueError(f'unexpected marks: {marks}')
        points = replay.cuts(entries, self.args.seed, self.args.samples)
        barriers = [i for i, reason in points if reason == 'flush/FUA']
        labels = {reason: i for i, reason in points}
        if not any(labels['mounted'] < i < labels['roll'] for i in barriers):
            raise ValueError('no flush or FUA during the workload')
        sampled = sum(reason == 'random' for _, reason in points)
        if not sampled:
            raise ValueError('no non-barrier write prefixes to sample')
        self.report(f'{len(entries)} entries, {len(barriers)} flush/FUA, {sampled} random, {len(points)} prefixes')
        return points

    def replay(self):
        image = self.tmp / 'base'
        if self.args.dry_run:
            self.report('# For each mark, flush/FUA and sampled write: advance base, then')
            self.check(image)
        else:
            with ((self.tmp / 'log').open('rb') as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as log,
                  image.open('r+b') as disk):
                entries = replay.parse(log, self.size)
                points = self.plan(entries)
                pos = 0
                for i, reason in points:
                    replay.advance(disk, log, entries[pos:i])
                    pos = i
                    self.report(f'[{self.checked + 1}/{len(points)}] prefix={i} {reason}')
                    self.check(image)
        # Independent check of the log reader, including sector addressing.
        self.cmd('cmp', image, self.tmp / 'data')

    def run(self):
        self.report(f'fs={self.args.fs} seed={self.args.seed} samples={self.args.samples}')
        # Only in our own mount namespace: never propagate mounts to the host.
        if self.args.dry_run:
            self.report('# os.unshare(CLONE_NEWNS); all mount commands below run in that namespace')
        else:
            os.unshare(os.CLONE_NEWNS)
        self.cmd('mount', '-n', '--make-rprivate', '/')
        self.cmd('mkdir', self.mnt, self.tmp / 'bin')
        self.cmd('chmod', '711', self.tmp)
        self.cmd('chown', f'{self.uid}:{self.gid}', self.tmp / 'bin')
        self.worker('build')
        self.record()
        self.replay()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--fs', choices=('ext4', 'xfs', 'btrfs'), default='ext4')
    parser.add_argument('--seed', type=int, default=19)
    parser.add_argument('--samples', type=int, default=32)
    parser.add_argument('--dry-run', action='store_true', help='print commands only (no sudo needed)')
    args = parser.parse_args()
    if args.samples < 1:
        parser.error('--samples must be positive')
    if args.dry_run:
        Run(args, Path('/var/tmp/kstash-power.EXAMPLE'), None).run()
        return 0
    if os.geteuid() or not all(0 < int(os.environ.get(k, 0)) < 2**32 - 1 for k in ('SUDO_UID', 'SUDO_GID')):
        parser.error('run with sudo from a non-root account, or use --dry-run')
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupt)
    os.nice(10)
    os.umask(0o077)
    start = time.monotonic()
    with open(__file__, 'rb') as lock:
        # Concurrent builds would share this checkout's release outputs.
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error('power-loss replay already running in this checkout')
        return execute(args, start)


def execute(args, start):
    tmp = Path(tempfile.mkdtemp(prefix='kstash-power.', dir='/var/tmp'))
    with (tmp / 'run.log').open('x') as log:
        run = Run(args, tmp, log)
        run.report(f'log: {log.name}')
        try:
            try:
                run.run()
            finally:
                # Never recurse, even if an unmount failed (rmdir then fails busy).
                for path in ('base', 'data', 'log', 'scratch', 'bin/driver'):
                    (tmp / path).unlink(missing_ok=True)
                for directory in (run.mnt, tmp / 'bin'):
                    if directory.exists():
                        directory.rmdir()
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
            run.failures += 1
            run.report(f'ERROR: {error}')
        run.report(f'{time.monotonic() - start:.1f}s: {run.checked} states checked, {run.wrong} wrong reads, '
                   f'{run.failures} failures; log: {log.name}')
        os.fchown(log.fileno(), run.uid, run.gid)
        os.chown(tmp, run.uid, run.gid)
        return int(bool(run.failures or interrupted))


if __name__ == '__main__':
    sys.exit(main())
