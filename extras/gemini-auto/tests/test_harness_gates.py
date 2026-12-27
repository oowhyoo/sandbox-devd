import pathlib
import py_compile
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


class HarnessGatesTest(unittest.TestCase):
    def test_python_files_compile(self):
        py_files = [
            ROOT / "gauto",
            ROOT / "gswarm",
            ROOT / "ghistory",
            ROOT / "gtask",
            ROOT / "ops" / "harnesscheck.py",
        ]
        for sub in ("app", "swarm", "history", "task", "tests"):
            py_files.extend(sorted((ROOT / sub).glob("*.py")))
        for path in py_files:
            with self.subTest(file=str(path.relative_to(ROOT))):
                py_compile.compile(str(path), doraise=True)

    def test_extension_js_syntax(self):
        js_files = sorted((ROOT / "extension").glob("*.js"))
        self.assertTrue(js_files, "Expected extension/*.js files")
        for path in js_files:
            with self.subTest(file=str(path.relative_to(ROOT))):
                proc = subprocess.run(
                    ["node", "--check", str(path)],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    msg=f"{path.name} failed node --check:\n{proc.stderr}",
                )

    def test_extension_version_bump_rule(self):
        sys.path.insert(0, str(ROOT / "ops"))
        import harnesscheck

        self.assertEqual(harnesscheck.verify_ext_version_bump("4.0.1", "4.0.1", ["extension/README.md"]), "")
        self.assertEqual(harnesscheck.verify_ext_version_bump("4.0.2", "4.0.1", ["extension/background.js"]), "")
        self.assertEqual(harnesscheck.verify_ext_version_bump("4.1.0", "4.0.9", ["extension/popup.js"]), "")
        err = harnesscheck.verify_ext_version_bump("4.0.1", "4.0.1", ["extension/background.js"])
        self.assertIn("without bumping version", err)
        err_bad = harnesscheck.verify_ext_version_bump("bad", "4.0.1", ["extension/background.js"])
        self.assertIn("invalid semver", err_bad)

    def test_skill_md_gates(self):
        sys.path.insert(0, str(ROOT / "ops"))
        import harnesscheck

        clean = "# My Skill\n\n## Workflow\n\n- Run the tool directly.\n"
        self.assertEqual(harnesscheck.verify_skill_md_content("skill/SKILL.md", clean), [])

        fenced = "# My Skill\n\n```markdown\n## Changelog\n- example inside fence\n```\n"
        self.assertEqual(harnesscheck.verify_skill_md_content("skill/SKILL.md", fenced), [])

        for heading in ("## Changelog", "## History", "### Version History"):
            bad_doc = f"# My Skill\n\n{heading}\n\n- v1.0 initial\n"
            errs = harnesscheck.verify_skill_md_content("skill/SKILL.md", bad_doc)
            self.assertTrue(any("forbidden changelog/history heading" in e for e in errs), msg=f"Failed for {heading}: {errs}")

        too_many_lines = "\n".join(f"line {i}" for i in range(harnesscheck.MAX_SKILL_MD_LINES + 1))
        errs_lines = harnesscheck.verify_skill_md_content("skill/SKILL.md", too_many_lines)
        self.assertTrue(any(f"> {harnesscheck.MAX_SKILL_MD_LINES}" in e for e in errs_lines))

        too_many_bytes = "# Skill\n\n" + ("a" * (harnesscheck.MAX_SKILL_MD_BYTES + 10))
        errs_bytes = harnesscheck.verify_skill_md_content("skill/SKILL.md", too_many_bytes)
        self.assertTrue(any(f"> {harnesscheck.MAX_SKILL_MD_BYTES}" in e for e in errs_bytes))

    def test_harnesscheck_gates(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "ops" / "harnesscheck.py")],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"harnesscheck.py failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
