# Linux power-loss replay

From the repository root, with `.kova` set up for your account:

```sh
sudo python3 -B tests/power_loss/run.py
```

Default: ext4. Add `--fs xfs` or `--fs btrfs` to test one of those instead. Allow roughly 1 GiB free under
`/var/tmp` (2 GiB for xfs) and a few minutes on an SSD; copying without reflinks or slow syncs can cost more.
Requires an executable `/var/tmp`, sudo, Python 3.12+ (`os.unshare`), the usual Kova and C build tools, Linux
mount namespaces, loop and `dm-log-writes` support. Fedora packages: `python3 gcc binutils coreutils diffutils util-linux kmod device-mapper
kernel-modules-core e2fsprogs` (optional `xfsprogs`, `btrfs-progs`). No download or external `replay-log`.

Use a trusted checkout. The script builds and runs the driver (including verification) as the invoking user.
Root runs `modprobe` for `loop` and `dm-log-writes` only if missing, formats a new regular file, and manages
images, devices and private mounts. No host mount changes. Each run uses fresh scratch space and a unique target;
a second invocation in the same checkout is refused. The early `losetup --detach` commands arm autoclear:
the runner holds the devices open until done. Ctrl-C requests cleanup after the current command. A hard kill
during setup or teardown can still leave resources; later runs never adopt or clean up previous runs.

Only the printed `/var/tmp/kstash-power.*/run.log` is kept: commands, writer stats, cut numbers, verifier results
and errors. A wrong read, crash, failed recovery, incomplete log or failed command fails the run.

The starting image is a clean filesystem, not a partial `mkfs`. Recording starts before mount. Cuts include
every logged flush/FUA, marks, and up to `--samples 32` other write prefixes drawn with `--seed 19`. These are
block events, not one event per `fsync`: the filesystem can combine syncs, and a mark does not force writeback.
The seed selects the same cuts for the same log, not the same I/O schedule across runs. See DESIGN.md §16.7.

Without root:

```sh
python3 -B tests/power_loss/run.py --dry-run  # commands only; placeholder loops and one replay iteration
python3 -B tests/power_loss/test_replay.py   # synthetic logs + real driver on ordinary directories
python3 -B tests/power_loss/test_run.py      # mocked device setup, interruptions and teardown
```
