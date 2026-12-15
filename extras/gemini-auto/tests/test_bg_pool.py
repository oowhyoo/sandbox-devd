import pathlib
import subprocess
import unittest


class BgPoolTest(unittest.TestCase):
    def test_bg_pool_regression_suite(self):
        tests_dir = pathlib.Path(__file__).resolve().parent
        common = tests_dir / "sw_vm_common.js"
        self.assertTrue(common.is_file(), "Expected shared tests/sw_vm_common.js substrate")
        for hname in ("pool_harness.js", "lease_harness.js", "history_harness.js"):
            self.assertIn("sw_vm_common", (tests_dir / hname).read_text(encoding="utf-8"))
        harness = tests_dir / "pool_harness.js"
        proc = subprocess.run(["node", str(harness)], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("Summary: 10/10 passed", proc.stdout)


if __name__ == "__main__":
    unittest.main()
