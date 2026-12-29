import pathlib
import subprocess
import unittest


class BgUsageTest(unittest.TestCase):
    def test_bg_usage_timeout_preserves_cache(self):
        harness = pathlib.Path(__file__).resolve().parent / "usage_harness.js"
        proc = subprocess.run(["node", str(harness)], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("Summary: 12/12 passed", proc.stdout)


if __name__ == "__main__":
    unittest.main()
