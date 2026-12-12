"""Exercise privileged control flow with no real devices or commands."""
from contextlib import nullcontext
from io import StringIO
from pathlib import Path
import signal
import stat
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import run


class Setup(unittest.TestCase):
    def setUp(self):
        args = SimpleNamespace(fs='ext4', dry_run=False, seed=19, samples=2)
        self.r = run.Run(args, Path('/var/tmp/kstash-power.TEST'), StringIO())
        self.addCleanup(setattr, run, 'interrupted', 0)
        self.process = self.enterContext(patch('subprocess.run'))

    def test_wrong_loop(self):
        for out in ('', '/dev/sda', '/dev/loop0\n/dev/loop1', '/dev/loop0'):
            self.process.return_value.stdout = out
            info = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=0)
            with patch.object(Path, 'read_text', return_value='/someone/else'), patch.object(Path, 'stat', return_value=info):
                with self.assertRaises((ValueError, RuntimeError)):
                    with self.r.loop(self.r.tmp / 'data'):
                        self.fail('used an unverified device')
        for call in self.process.call_args_list:
            self.assertEqual(call.args[0][:3], ['losetup', '--find', '--show'])

    def test_loop_setup_error(self):
        self.process.return_value.stdout = '/dev/loop19'
        with patch.object(run, 'check_device', side_effect=OSError('sysfs')), self.assertRaises(OSError):
            with self.r.loop(self.r.tmp / 'log'):
                self.fail('used an unchecked loop')
        self.assertEqual(self.process.call_args.args[0], ['losetup', '--detach', '/dev/loop19'])

    def test_loop_lifetime(self):
        self.process.return_value.stdout = '/dev/loop19'
        pin = StringIO()
        with patch.object(run, 'check_device'), patch('builtins.open', return_value=pin), self.assertRaises(ValueError):
            with self.r.loop(self.r.tmp / 'log') as dev:
                self.assertEqual(self.process.call_args.args[0], ['losetup', '--detach', dev])
                self.assertFalse(pin.closed)
                raise ValueError('abort')
        self.assertTrue(pin.closed)

    def test_full_log_during_cleanup(self):
        with patch.object(self.r.log, 'write', side_effect=OSError('full')):
            self.r.cmd('umount', self.r.mnt, cleanup=True)
        self.process.assert_called_once()

    def test_interrupt_after_mount(self):
        def command(argv, **options):
            if argv[0] == 'mount':
                run.interrupt(signal.SIGINT, None)
            return subprocess.CompletedProcess(argv, 0, '')

        self.process.side_effect = command
        with self.assertRaises(InterruptedError):
            with self.r.mounted('fake'):
                self.fail('ignored SIGINT')
        self.assertEqual([c.args[0][0] for c in self.process.call_args_list], ['mount', 'umount'])

    def test_partial_mount_and_busy_unmount(self):
        self.process.side_effect = [subprocess.CalledProcessError(1, 'mount'),
                                    subprocess.CalledProcessError(1, 'umount'),
                                    subprocess.CompletedProcess([], 0, '')]
        with patch.object(Path, 'is_mount', return_value=True), self.assertRaises(subprocess.CalledProcessError):
            with self.r.mounted('fake'):
                self.fail('used failed mount')
        self.assertEqual([c.args[0][0] for c in self.process.call_args_list], ['mount', 'umount', 'umount'])
        self.assertIn('--lazy', self.process.call_args.args[0])

    def test_failed_verification(self):
        with patch.object(self.r, 'loop', return_value=nullcontext('fake')), patch.object(self.r, 'report'):
            for rc in (2, 1, -signal.SIGABRT):
                with patch.object(self.r, 'worker', side_effect=subprocess.CalledProcessError(rc, 'verify')):
                    self.r.check(self.r.tmp / 'base')
        self.assertEqual((self.r.checked, self.r.wrong, self.r.failures), (3, 1, 3))
        self.assertEqual([c.args[0][0] for c in self.process.call_args_list], ['cp', 'mount', 'chown', 'umount'] * 3)

    def test_abort_during_recording(self):
        def fail(stage):
            self.assertTrue(any(c.args[0][:3] == ['dmsetup', 'remove', '--deferred']
                                for c in self.process.call_args_list))
            raise ValueError('abort')

        with (patch.object(self.r, 'loop', return_value=nullcontext('fake')), patch.object(run, 'check_device'),
              patch.object(self.r, 'worker', side_effect=fail), self.assertRaises(ValueError)):
            self.r.record()
        commands = [c.args[0] for c in self.process.call_args_list]
        self.assertEqual(commands[-3][-1], '@cancel_deferred_remove')
        self.assertEqual(commands[-2][0], 'umount')
        self.assertEqual(commands[-1][:3], ['dmsetup', 'remove', '--retry'])

    def test_partial_target(self):
        def command(argv, **options):
            if argv[:2] == ['dmsetup', 'create']:
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 0, '')

        self.process.side_effect = command
        with patch.object(self.r, 'loop', return_value=nullcontext('fake')), self.assertRaises(subprocess.CalledProcessError):
            self.r.record()
        create, remove = [c.args[0] for c in self.process.call_args_list if c.args[0][0] == 'dmsetup']
        self.assertEqual(remove[:2], ['dmsetup', 'remove'])
        # A creation failure might mean a name collision. Never remove by name.
        self.assertNotIn(self.r.name, remove)
        self.assertEqual(create[create.index('--uuid') + 1], remove[remove.index('--uuid') + 1])


if __name__ == '__main__':
    unittest.main()
