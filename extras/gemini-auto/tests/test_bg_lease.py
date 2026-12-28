import pathlib
import subprocess
import unittest


class BgLeaseTest(unittest.TestCase):
    def test_bg_lease_regression_suite(self):
        harness = pathlib.Path(__file__).resolve().parent / "lease_harness.js"
        proc = subprocess.run(["node", str(harness)], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("Summary: 17/17 passed", proc.stdout)

    def test_content_lease_multiline_composer(self):
        harness = pathlib.Path(__file__).resolve().parent / "content_lease_harness.js"
        proc = subprocess.run(["node", str(harness)], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("Summary: 11/11 passed", proc.stdout)


if __name__ == "__main__":
    unittest.main()
