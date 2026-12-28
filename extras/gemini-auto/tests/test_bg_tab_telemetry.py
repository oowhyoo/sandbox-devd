import pathlib
import subprocess
import unittest


class BgTabTelemetryTest(unittest.TestCase):
    def test_bg_tab_telemetry_lifecycle_and_snapshots(self):
        harness = pathlib.Path(__file__).resolve().parent / "tab_telemetry_harness.js"
        proc = subprocess.run(["node", str(harness)], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
        self.assertIn("Summary: 5/5 passed", proc.stdout)


if __name__ == "__main__":
    unittest.main()
