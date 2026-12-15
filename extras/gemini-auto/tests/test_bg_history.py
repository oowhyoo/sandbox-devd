import pathlib
import subprocess
import unittest


class BgHistoryTest(unittest.TestCase):
    def test_bg_history_regression_suite(self):
        harness = pathlib.Path(__file__).resolve().parent / "history_harness.js"
        proc = subprocess.run(["node", str(harness)], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("Summary: 4/4 passed", proc.stdout)


if __name__ == "__main__":
    unittest.main()
