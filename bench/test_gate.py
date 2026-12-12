"""Run with python3 bench/test_gate.py; no store or timing dependencies."""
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
        for be in ("kstash", "sqlite", "sqlite16k", "lmdb"):
            r = passing_run()
            r[be]["failed"] = ("1", None)
            self.assertTrue(gate.verdict([r, passing_run()], "kstash", 256))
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


if __name__ == "__main__":
    unittest.main()
