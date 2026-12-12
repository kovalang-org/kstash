"""Unprivileged checks: python3 -B tests/power_loss/test_replay.py"""
from io import BytesIO
import os
from pathlib import Path
import shutil
import struct
import tempfile
import unittest

import replay
import worker


def synthetic(sector):
    def header(start, count, flags, mark=b''):
        return (struct.pack('<4Q', start, count, flags, len(mark)) + mark).ljust(sector, b'\0')

    return b''.join([
        struct.pack('<3QI', 0x6a736677736872, 1, 8, sector).ljust(sector, b'\0'),
        header(0, 0, 8, b'start'),
        header(1, 2, 16), b'a' * sector, b'b' * sector,
        header(0, 0, 1),
        header(2, 1, 2), b'c' * sector,
        header(0, 1, 0), b'd' * sector,
        header(1, 1, 0), b'e' * sector,
        header(2, 1, 3), b'f' * sector,
        header(0, 0, 8, b'dm-log-writes-end'),
    ])


class Replay(unittest.TestCase):
    def test_prefixes(self):
        for sector in (512, 4096):
            log = synthetic(sector)
            entries = replay.parse(log, 3 * sector)
            points = replay.cuts(entries, 19, 1)
            self.assertEqual(points, replay.cuts(entries, 19, 1))
            self.assertEqual([i for i, reason in points if reason != 'random'], [1, 3, 4, 6, 7, 8])
            self.assertIn([i for i, reason in points if reason == 'random'], [[2], [5]])
            image = BytesIO(b'-' * (3 * sector))
            pos = 0
            for i, _ in points:
                replay.advance(image, log, entries[pos:i])
                pos = i
                expected = ['---', '-ab', '-ab', '-ac', 'dac', 'dec', 'def', 'def'][i - 1]
                self.assertEqual(image.getvalue(), b''.join(c.encode() * sector for c in expected))

    def test_reject_bad_logs(self):
        log = synthetic(512)
        for bad in (log[:20], bytes(8) + log[8:], log[:2600], log[:-1], log[:-512] + log[512:1024]):
            with self.assertRaises(ValueError):
                replay.parse(bad, 1536)
        with self.assertRaises(ValueError):
            replay.parse(log, 1024)

    def test_driver(self):
        # Verify independent snapshots, including the case that nothing survived.
        with tempfile.TemporaryDirectory(dir='/var/tmp') as tmp:
            root = Path(tmp)
            (root / 'bin').mkdir()
            (root / 'mnt').mkdir()
            self.assertEqual(worker.main(tmp, 'build'), 0)
            for stage in [None, *worker.STAGES]:
                if stage:
                    self.assertEqual(worker.main(tmp, stage), 0)
                shutil.copytree(root / 'mnt', root / 'saved')
                self.assertEqual(worker.main(tmp, 'verify'), 0)
                shutil.rmtree(root / 'mnt')
                (root / 'saved').rename(root / 'mnt')


if __name__ == '__main__':
    os.nice(10)
    unittest.main()
