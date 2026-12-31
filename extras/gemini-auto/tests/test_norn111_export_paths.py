import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import pathlib
import unittest
from unittest import mock

GTASK_PATH = pathlib.Path(__file__).resolve().parent.parent / "gtask"


def _load_gtask_module():
    loader = importlib.machinery.SourceFileLoader("gtask_cli_norn111", str(GTASK_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestNorn111GtaskExportPaths(unittest.TestCase):
    def setUp(self):
        self.gtask = _load_gtask_module()

    def _args(self, as_json: bool) -> argparse.Namespace:
        return argparse.Namespace(
            task_id="t_demo1",
            include_thoughts=False,
            force=False,
            json=as_json,
        )

    def test_handle_export_includes_exported_files_in_text_and_json(self):
        md_path = "/tmp/accounts/pro/history/chats/abcdef0123456789.md"
        fake_res = {
            "ok": True,
            "task_id": "t_demo1",
            "account": "pro",
            "chat_url": "https://gemini.google.com/app/abcdef0123456789",
            "exported": ["abcdef0123456789"],
            "skipped": [],
            "failed": [],
            "exported_files": [md_path],
            "aborted_reason": None,
        }
        with mock.patch.object(self.gtask, "TaskStore"), mock.patch.object(
            self.gtask, "cmd_export", return_value=fake_res
        ):
            buf_text = io.StringIO()
            with contextlib.redirect_stdout(buf_text):
                rc_text = self.gtask._handle_export(self._args(as_json=False))
            self.assertEqual(rc_text, 0)
            self.assertIn(f"files=[{md_path}]", buf_text.getvalue())

            buf_json = io.StringIO()
            with contextlib.redirect_stdout(buf_json):
                rc_json = self.gtask._handle_export(self._args(as_json=True))
            self.assertEqual(rc_json, 0)
            doc = json.loads(buf_json.getvalue())
            self.assertEqual(doc["exported_files"], [md_path])

    def test_handle_export_omits_files_suffix_when_empty(self):
        fake_res = {
            "ok": False,
            "task_id": "t_demo2",
            "account": "pro",
            "chat_url": "https://gemini.google.com/app/1122334455667788",
            "exported": [],
            "skipped": [],
            "failed": [{"chat_id": "1122334455667788", "code": "ERR_EMPTY_EXPORT", "message": "empty"}],
            "exported_files": [],
            "aborted_reason": None,
        }
        with mock.patch.object(self.gtask, "TaskStore"), mock.patch.object(
            self.gtask, "cmd_export", return_value=fake_res
        ):
            buf_text = io.StringIO()
            with contextlib.redirect_stdout(buf_text):
                rc_text = self.gtask._handle_export(self._args(as_json=False))
            self.assertEqual(rc_text, 1)
            self.assertNotIn("files=", buf_text.getvalue())

            buf_json = io.StringIO()
            with contextlib.redirect_stdout(buf_json):
                rc_json = self.gtask._handle_export(self._args(as_json=True))
            self.assertEqual(rc_json, 1)
            doc = json.loads(buf_json.getvalue())
            self.assertEqual(doc["exported_files"], [])


if __name__ == "__main__":
    unittest.main()
