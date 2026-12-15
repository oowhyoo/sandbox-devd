import pathlib
import subprocess
import unittest


class DesktopNotifierTest(unittest.TestCase):
    def test_desktop_notifier_regression_suite(self):
        harness = pathlib.Path(__file__).resolve().parent / "notifier_harness.js"
        proc = subprocess.run(["node", str(harness)], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("Summary: 14/14 passed", proc.stdout)


if __name__ == "__main__":
    unittest.main()
