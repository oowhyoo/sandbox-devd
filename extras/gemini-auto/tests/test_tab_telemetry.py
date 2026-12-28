import json
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(ROOT / "app")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import tab_telemetry


def _write_proc_pid(proc_root: pathlib.Path, pid: int, cmdline_parts: list, smaps_text=None, status_text=None):
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "cmdline").write_bytes(b"\x00".join(p.encode("utf-8") for p in cmdline_parts) + b"\x00")
    if smaps_text is not None:
        (pdir / "smaps_rollup").write_text(smaps_text, encoding="utf-8")
    if status_text is not None:
        (pdir / "status").write_text(status_text, encoding="utf-8")


class TabTelemetryMemoryTests(unittest.TestCase):
    def test_collect_memory_metrics_smaps_rollup_and_cgroup(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            proc = root / "proc"
            cgroup = root / "cgroup"
            proc.mkdir()
            cgroup.mkdir()

            # 642.5 MiB current, 418.2 MiB anon
            (cgroup / "memory.current").write_text(str(int(642.5 * 1024 * 1024)) + "\n", encoding="utf-8")
            (cgroup / "memory.stat").write_text("file 104857600\nanon " + str(int(418.2 * 1024 * 1024)) + "\n", encoding="utf-8")

            # Browser process
            _write_proc_pid(
                proc, 100, ["/usr/bin/chromium", "--no-sandbox"],
                smaps_text="Rss: 204800 kB\nPss: 102400 kB\nPss_Anon: 81920 kB\n",
            )
            # Renderer 1
            _write_proc_pid(
                proc, 101, ["/usr/lib/chromium/chrome", "--type=renderer", "--lang=en-US"],
                smaps_text="Rss: 307200 kB\nPss: 153600 kB\nPss_Anon: 122880 kB\n",
            )
            # Renderer 2
            _write_proc_pid(
                proc, 102, ["/usr/bin/chromium-browser", "--type=renderer"],
                smaps_text="Rss: 102400 kB\nPss: 51200 kB\nPss_Anon: 40960 kB\n",
            )
            # GPU process
            _write_proc_pid(
                proc, 103, ["/usr/bin/chromium", "--type=gpu-process"],
                smaps_text="Rss: 102400 kB\nPss: 61440 kB\nPss_Anon: 30720 kB\n",
            )
            # Utility (other)
            _write_proc_pid(
                proc, 104, ["/usr/bin/chromium", "--type=utility"],
                smaps_text="Rss: 51200 kB\nPss: 20480 kB\nPss_Anon: 10240 kB\n",
            )
            # Non-chromium process (ignored)
            _write_proc_pid(
                proc, 105, ["/usr/bin/python3", "bridge.py"],
                smaps_text="Rss: 999999 kB\nPss: 999999 kB\nPss_Anon: 999999 kB\n",
            )

            mem = tab_telemetry.collect_memory_metrics(proc_root=proc, cgroup_root=cgroup)
            self.assertEqual(mem["source"], "smaps_rollup")
            self.assertEqual(mem["cgroup_current_mb"], 642.5)
            self.assertEqual(mem["cgroup_anon_mb"], 418.2)
            self.assertEqual(mem["renderer_count"], 2)
            self.assertEqual(mem["browser_pss_mb"], 100.0)
            self.assertEqual(mem["renderer_pss_mb"], 200.0)
            self.assertEqual(mem["renderer_anon_mb"], 160.0)
            self.assertEqual(mem["gpu_pss_mb"], 60.0)
            self.assertEqual(mem["other_pss_mb"], 20.0)
            self.assertEqual(mem["chrome_pss_mb"], 380.0)
            self.assertEqual(mem["chrome_rss_mb"], 750.0)

    def test_collect_memory_metrics_falls_back_to_status_vmrss(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            proc = root / "proc"
            cgroup = root / "cgroup"
            proc.mkdir()
            cgroup.mkdir()

            _write_proc_pid(
                proc, 200, ["/usr/bin/chromium", "--type=renderer"],
                smaps_text=None,
                status_text="Name:\tchrome\nVmRSS:\t  102400 kB\n",
            )
            mem = tab_telemetry.collect_memory_metrics(proc_root=proc, cgroup_root=cgroup)
            self.assertEqual(mem["source"], "status_rss_fallback")
            self.assertEqual(mem["renderer_count"], 1)
            self.assertEqual(mem["renderer_pss_mb"], 100.0)
            self.assertEqual(mem["chrome_pss_mb"], 100.0)
            self.assertEqual(mem["chrome_rss_mb"], 100.0)
            self.assertIsNone(mem["cgroup_current_mb"])
            self.assertIsNone(mem["cgroup_anon_mb"])


class TabTelemetryStorageTests(unittest.TestCase):
    def test_append_sanitize_retention_and_compaction(self):
        with tempfile.TemporaryDirectory() as td:
            state = pathlib.Path(td)
            now = 1_800_000_000.0

            # Sanitization strips paths/query params from unmanaged_hosts
            sanitized = tab_telemetry.sanitize_tabs_payload({
                "total": 3,
                "managed": 1,
                "unmanaged": 2,
                "by_role": {"leased": 1, "blank": 1, "auth": 1, "bogus": 99},
                "empty_count": 2,
                "idle_over_60s": 1,
                "idle_over_180s": 0,
                "max_idle_s": 90,
                "discarded": 0,
                "unmanaged_hosts": {
                    "https://accounts.google.com/v3/signin?secret=123": 1,
                    "about:blank": 1,
                    "chrome://newtab/?foo=bar": 2,
                },
            })
            self.assertNotIn("bogus", sanitized["by_role"])
            self.assertEqual(sanitized["unmanaged_hosts"]["accounts.google.com"], 1)
            self.assertEqual(sanitized["unmanaged_hosts"]["about:blank"], 1)
            self.assertEqual(sanitized["unmanaged_hosts"]["chrome://newtab"], 2)
            for k in sanitized["unmanaged_hosts"]:
                self.assertNotIn("secret=123", k)
                self.assertNotIn("/v3/signin", k)

            # Old record (8 days ago) + recent records
            tab_telemetry.append_telemetry_record(
                state,
                {"sample_reason": "periodic", "tabs": sanitized, "mem": {"chrome_pss_mb": 100.0}},
                now=now - 8 * 86400,
            )
            for i in range(40):
                tab_telemetry.append_telemetry_record(
                    state,
                    {"sample_reason": "periodic", "tabs": sanitized, "mem": {"chrome_pss_mb": 100.0 + i}},
                    now=now - (40 - i) * 60,
                    max_bytes=2000,
                    target_bytes=1000,
                )

            tfile = state / tab_telemetry.TELEMETRY_FILENAME
            self.assertTrue(tfile.is_file())
            self.assertLessEqual(tfile.stat().st_size, 2000)
            lines = tfile.read_text(encoding="utf-8").splitlines()
            self.assertGreater(len(lines), 0)
            epochs = [json.loads(ln)["epoch"] for ln in lines]
            self.assertTrue(all(ep >= now - tab_telemetry.RETENTION_SEC for ep in epochs))
            # Isolated from events.jsonl and diagnostics.jsonl
            self.assertFalse((state / "events.jsonl").exists())
            self.assertFalse((state / "diagnostics.jsonl").exists())


class TabTelemetryReportTests(unittest.TestCase):
    def test_build_tab_report_metrics_regression_and_churn(self):
        with tempfile.TemporaryDirectory() as td:
            state = pathlib.Path(td)
            now = 1_800_000_000.0

            # Write 12 telemetry samples 60s apart with exact linear relationship:
            # renderer_pss_mb = 50 + 30 * tabs.total
            for i in range(12):
                total_tabs = 2 + (i % 6)  # 2..7
                empty_tabs = 1 if i % 2 == 0 else 2
                rec = {
                    "sample_reason": "periodic",
                    "ext_version": "4.0.32",
                    "mode": "guard",
                    "passive_guard": True,
                    "tabs": {
                        "total": total_tabs,
                        "managed": total_tabs - 1,
                        "unmanaged": 1,
                        "by_role": {
                            "leased": 1,
                            "warm": 1,
                            "passive": max(0, total_tabs - 3),
                            "history": 0,
                            "usage": 0,
                            "orphan_hub": 0,
                            "blank": 1,
                            "auth": 0,
                            "other": 0,
                        },
                        "empty_count": empty_tabs,
                        "idle_over_60s": 1,
                        "idle_over_180s": 0,
                        "max_idle_s": 120,
                        "discarded": 0,
                        "unmanaged_hosts": {"about:blank": 1},
                    },
                    "mem": {
                        "cgroup_current_mb": 400.0 + 30.0 * total_tabs,
                        "cgroup_anon_mb": 250.0 + 25.0 * total_tabs,
                        "chrome_pss_mb": 300.0 + 30.0 * total_tabs,
                        "renderer_pss_mb": 50.0 + 30.0 * total_tabs,
                        "source": "smaps_rollup",
                    },
                }
                tab_telemetry.append_telemetry_record(state, rec, now=now - (12 - i) * 60)

            # Write events.jsonl with closures, warm hits/recycles, reopen churn, and long-lived empty tab
            events = [
                {"epoch": now - 600, "kind": "warm_tab_claimed", "tab_id": 10},
                {"epoch": now - 550, "kind": "warm_tab_claimed", "tab_id": 11},
                {"epoch": now - 500, "kind": "warm_tab_claimed", "tab_id": 12},
                {"epoch": now - 450, "kind": "warm_tab_recycled", "tab_id": 13, "role": "WARM", "origin": "warm_pool", "age_s": 700, "idle_s": 700, "had_chat": False, "close_reason": "warm_recycled"},
                {"epoch": now - 400, "kind": "idle_passive_tab_closed", "tab_id": 14, "url": "https://gemini.google.com/app/chat_churn1", "role": "PASSIVE", "origin": "pool_open", "age_s": 300, "idle_s": 200, "had_chat": True, "close_reason": "idle_passive"},
                # Reopened within 30s -> counts as reopen_churn_60s!
                {"epoch": now - 370, "kind": "tab_opened", "tab_id": 15, "url": "https://gemini.google.com/app/chat_churn1", "role": "PASSIVE", "origin": "pool_open", "url_kind": "chat"},
                {"epoch": now - 300, "kind": "idle_passive_tab_closed", "tab_id": 16, "url": "https://gemini.google.com/app/chat_no_churn", "role": "PASSIVE", "origin": "pool_open", "age_s": 400, "idle_s": 240, "had_chat": True, "close_reason": "idle_passive"},
                # Long-lived empty orphan tab
                {"epoch": now - 200, "kind": "orphan_hub_tab_closed", "tab_id": 17, "url": "https://gemini.google.com/app", "role": "ORPHAN", "origin": "fallback_hub", "age_s": 900, "idle_s": 900, "had_chat": False, "close_reason": "orphan_hub"},
            ]
            (state / "events.jsonl").write_text(
                "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
            )

            rep = tab_telemetry.build_tab_report(state, since_sec=3600, now=now, account="pro01")
            self.assertEqual(rep["account"], "pro01")
            self.assertEqual(rep["samples"], 12)
            self.assertAlmostEqual(rep["memory"]["mb_per_tab"], 30.0, places=2)
            self.assertGreater(rep["capacity"]["empty_tab_ratio"], 0.0)
            self.assertLess(rep["capacity"]["empty_tab_ratio"], 1.0)
            self.assertEqual(rep["role_tab_minutes"]["leased"], 12.0)
            self.assertEqual(rep["role_tab_minutes"]["blank"], 12.0)
            self.assertEqual(rep["closures"]["by_reason"]["idle_passive"], 2)
            self.assertEqual(rep["closures"]["by_reason"]["warm_recycled"], 1)
            self.assertEqual(rep["closures"]["by_reason"]["orphan_hub"], 1)
            self.assertAlmostEqual(rep["closures"]["warm_hit_rate"], 0.75, places=4)
            self.assertEqual(rep["closures"]["reopen_churn_60s"]["count"], 1)
            self.assertEqual(rep["closures"]["reopen_churn_60s"]["closed_passive_count"], 2)
            self.assertAlmostEqual(rep["closures"]["reopen_churn_60s"]["rate"], 0.5, places=4)
            self.assertEqual(len(rep["long_lived_empty_tabs"]), 2)

            txt = tab_telemetry.format_tab_report_text(rep)
            self.assertIn("pro01", txt)
            self.assertIn("30.0", txt)

    def test_mb_per_tab_is_none_with_fewer_than_10_samples(self):
        with tempfile.TemporaryDirectory() as td:
            state = pathlib.Path(td)
            now = 1_800_000_000.0
            for i in range(5):
                tab_telemetry.append_telemetry_record(
                    state,
                    {
                        "sample_reason": "periodic",
                        "tabs": {"total": i + 1, "managed": i + 1, "unmanaged": 0, "by_role": {}, "empty_count": 0},
                        "mem": {"renderer_pss_mb": 100.0 + 20.0 * i},
                    },
                    now=now - (5 - i) * 60,
                )
            rep = tab_telemetry.build_tab_report(state, since_sec=3600, now=now, account="pro01")
            self.assertIsNone(rep["memory"]["mb_per_tab"])


class BridgeAndCliTabTelemetryTests(unittest.TestCase):
    def test_bridge_handles_tab_telemetry_and_periodic_no_ext_isolated(self):
        import asyncio
        import bridge as bridge_mod

        with tempfile.TemporaryDirectory() as td:
            state = pathlib.Path(td)
            cfg = bridge_mod.BridgeConfig(state_dir=state, sock_path=state / "sup.sock", ws_port=0)
            br = bridge_mod.ExtensionBridge(cfg)
            br.mode = "guard"
            br.passive_guard = True
            br.summary["ext_version"] = "4.0.32"

            frame = {
                "type": "TAB_TELEMETRY",
                "sample_reason": "tab_delta",
                "ext_version": "4.0.32",
                "tabs": {
                    "total": 4, "managed": 3, "unmanaged": 1,
                    "by_role": {"leased": 1, "warm": 1, "passive": 1, "blank": 1},
                    "empty_count": 2, "idle_over_60s": 1, "idle_over_180s": 0,
                    "max_idle_s": 95, "discarded": 0,
                    "unmanaged_hosts": {"about:blank": 1},
                },
            }
            asyncio.run(br._handle_ws_message(frame, conn_gen=1))
            br.record_tab_telemetry({"sample_reason": "periodic_no_ext", "tabs": None})

            tfile = state / tab_telemetry.TELEMETRY_FILENAME
            self.assertTrue(tfile.is_file())
            rows = [json.loads(ln) for ln in tfile.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["sample_reason"], "tab_delta")
            self.assertEqual(rows[0]["tabs"]["total"], 4)
            self.assertIn("chrome_pss_mb", rows[0]["mem"])
            self.assertEqual(rows[1]["sample_reason"], "periodic_no_ext")
            self.assertIsNone(rows[1]["tabs"])
            self.assertIn("chrome_pss_mb", rows[1]["mem"])
            # Must NOT touch events.jsonl or diagnostics.jsonl
            self.assertFalse((state / "events.jsonl").exists())
            self.assertFalse((state / "diagnostics.jsonl").exists())

    def test_gauto_tab_report_cli_single_and_all(self):
        import os
        import subprocess

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            import account_ctx

            ctx_a = account_ctx.add_account("alpha", port=6081, root=base)
            ctx_b = account_ctx.add_account("beta", port=6082, root=base)
            tab_telemetry.append_telemetry_record(
                ctx_a.state_dir,
                {"sample_reason": "periodic", "tabs": {"total": 3, "managed": 2, "unmanaged": 1, "by_role": {"leased": 1, "warm": 1, "blank": 1}, "empty_count": 2}, "mem": {"chrome_pss_mb": 200.0, "renderer_pss_mb": 120.0}},
            )
            tab_telemetry.append_telemetry_record(
                ctx_b.state_dir,
                {"sample_reason": "periodic", "tabs": {"total": 1, "managed": 1, "unmanaged": 0, "by_role": {"warm": 1}, "empty_count": 1}, "mem": {"chrome_pss_mb": 150.0, "renderer_pss_mb": 80.0}},
            )
            env = dict(os.environ, GAUTO_ROOT=str(base))
            gauto_bin = str(ROOT / "gauto")

            p1 = subprocess.run([sys.executable, gauto_bin, "tab-report", "--since", "24h", "--json"], capture_output=True, text=True, env=env, timeout=15)
            self.assertEqual(p1.returncode, 0, msg=p1.stderr)
            d1 = json.loads(p1.stdout)
            self.assertEqual(d1["account"], "alpha")
            self.assertEqual(d1["samples"], 1)

            p2 = subprocess.run([sys.executable, gauto_bin, "tab-report", "--account", "all", "--since", "24h", "--json"], capture_output=True, text=True, env=env, timeout=15)
            self.assertEqual(p2.returncode, 0, msg=p2.stderr)
            d2 = json.loads(p2.stdout)
            self.assertEqual(len(d2["accounts"]), 2)
            self.assertEqual({a["account"] for a in d2["accounts"]}, {"alpha", "beta"})

            p3 = subprocess.run([sys.executable, gauto_bin, "tab-report", "--account", "all"], capture_output=True, text=True, env=env, timeout=15)
            self.assertEqual(p3.returncode, 0, msg=p3.stderr)
            self.assertIn("alpha", p3.stdout)
            self.assertIn("beta", p3.stdout)


if __name__ == "__main__":
    unittest.main()
