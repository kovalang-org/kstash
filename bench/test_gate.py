"""Run with python3 bench/test_gate.py; build the bench first for the libmdbx test."""
import fcntl
import json
import os
import select
import subprocess
import tempfile
import time
import unittest

import gate


def passing_run():
    run = {}
    for be in ("kstash", "sqlite", "sqlite16k", "lmdb", "mdbx"):
        cost = 1 if be == "kstash" else 2
        r = run[be] = {key: (str(cost), cost) for _, key, _ in gate.ROWS}
        for key in ("wrong", "errors", "failed"):
            r[key] = ("0", None)
        for store in ("small", "full scattered", "full together"):
            r[f"misses {store}"] = 0
        for k in (1, 4, 12):
            r[f"edit written mean K={k}"] = 4096
    return run


class Gate(unittest.TestCase):
    def test_comparisons(self):
        runs = [passing_run(), passing_run()]
        self.assertFalse(gate.verdict(runs, "kstash", 256))
        for run in runs:
            for be in ("sqlite", "sqlite16k", "lmdb", "mdbx"):
                for _, key, _ in gate.ROWS:
                    if key in ("busy K=12", "wrong", "errors", "failed", "misses"):
                        continue
                    required = be in ("sqlite", "sqlite16k") or (be == "lmdb" and "lookup" in key)
                    for cell in (("tie", 1), ("faster", 0), gate.NONE):
                        run[be][key] = cell
                        self.assertEqual(bool(gate.verdict(runs, "kstash", 256)), required, (be, key, cell))
                    run[be][key] = ("2", 2)

    def test_incomplete_or_invalid(self):
        self.assertTrue(gate.verdict([passing_run()], "kstash", 256))
        for be in passing_run():
            r = passing_run()
            r[be]["failed"] = ("1", None)
            self.assertTrue(gate.verdict([r, passing_run()], "kstash", 256))
        for be in ("kstash", "sqlite", "sqlite16k", "lmdb"):
            r = passing_run()
            del r[be]
            self.assertTrue(gate.verdict([passing_run(), r], "kstash", 256))
        for key in ("syscalls", "disk", "disk apparent", "wrong", "errors", "misses small",
                    "edit written mean K=1", "edit written mean K=4", "edit written mean K=12"):
            r = passing_run()
            del r["kstash"][key]
            self.assertTrue(gate.verdict([passing_run(), r], "kstash", 256), key)

    def test_limits(self):
        for key in ("disk", "disk apparent"):
            r = passing_run()
            r["kstash"][key] = ("1.2", 1.2)  # beats both baselines but exceeds the budget bar
            self.assertTrue(gate.verdict([r, passing_run()], "kstash", 1))
        for k in (1, 4, 12):
            r = passing_run()
            r["kstash"][f"edit written mean K={k}"] = 4097
            self.assertTrue(gate.verdict([r, passing_run()], "kstash", 256))

    def test_written(self):
        self.assertEqual(gate.written_cost([]), (gate.NONE, None))
        self.assertEqual(gate.written_cost([1024, 1024, 10240]), (("1.0 / 4.0 / 10.0", 1024), 4096))
        self.assertGreater(gate.written_cost([1024, 1024, 10241])[1], 4096)

    def test_even_median(self):
        self.assertEqual(gate.med_p95([2, 1, 4, 3])[1], 2.5)


@unittest.skipUnless(os.path.isfile(gate.BENCH), "run bench/build.sh for the libmdbx test")
class MdbxOpen(unittest.TestCase):
    def test_lock_conflict(self):
        with tempfile.TemporaryDirectory(dir="/var/tmp") as d:
            cmd = [gate.BENCH, "build", f"dir={d}", *gate.CONFIG["mdbx"]]
            subprocess.run(cmd, check=True, capture_output=True, timeout=5)
            with open(f"{d}/mdbx.lck", "r+b") as lock, open(f"{d}/mdbx.dat", "r+b") as data:
                # Force lck_seize down the shared-lock path, then deny its data-file byte lock.
                fcntl.lockf(lock, fcntl.LOCK_SH, 1)
                fcntl.lockf(data, fcntl.LOCK_EX)
                start = time.monotonic()
                failed = subprocess.run(cmd, capture_output=True, timeout=5)
                self.assertGreaterEqual(time.monotonic() - start, 1)
                self.assertEqual(failed.returncode, 2)
                self.assertIn(b"bench: mdbx open:", failed.stderr)

                with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
                    try:
                        # Wait for the first conflict, not an estimate of process startup time.
                        self.assertTrue(select.select([p.stderr], [], [], 5)[0])
                        time.sleep(0.05)
                        fcntl.lockf(data, fcntl.LOCK_UN)
                        fcntl.lockf(lock, fcntl.LOCK_UN, 1)
                        out, err = p.communicate(timeout=5)
                    finally:
                        p.kill()
                self.assertIn(b"lock-against-without-lck", err)
                self.assertEqual(p.returncode, 0, err[-300:])
                row = json.loads(out)
                self.assertGreaterEqual(row["open_us"], 50_000)
                self.assertEqual((row["hits"], row["wrong"], row["errors"]), (gate.BODIES, 0, 0))


if __name__ == "__main__":
    unittest.main()
