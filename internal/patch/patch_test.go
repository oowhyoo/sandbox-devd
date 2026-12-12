package patch

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"devd/internal/pathguard"
)

func newTestGuard(t *testing.T) (*pathguard.Guard, string) {
	t.Helper()
	home := t.TempDir()
	g, err := pathguard.New(home, []string{home})
	if err != nil {
		t.Fatalf("pathguard.New: %v", err)
	}
	return g, home
}

func TestParseStrictAndLenient(t *testing.T) {
	if _, err := Parse("bad"); err == nil {
		t.Fatal("expected error for missing Begin Patch")
	}
	if _, err := Parse("*** Begin Patch\nbad"); err == nil {
		t.Fatal("expected error for missing End Patch")
	}

	hunks, err := Parse("*** Begin Patch \n*** Add File: foo\n+hi\n *** End Patch")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if len(hunks) != 1 || hunks[0].Kind != HunkAdd || hunks[0].Path != "foo" || hunks[0].Contents != "hi\n" {
		t.Fatalf("unexpected hunks: %+v", hunks)
	}

	// Lenient heredoc unwrapping (Codex parser.rs)
	lenient := "<<'EOF'\n*** Begin Patch\n*** Add File: a.txt\n+hello\n*** End Patch\nEOF\n"
	hunks, err = Parse(lenient)
	if err != nil || len(hunks) != 1 || hunks[0].Contents != "hello\n" {
		t.Fatalf("lenient parse failed: err=%v hunks=%+v", err, hunks)
	}

	// Empty update hunk without move must fail
	if _, err := Parse("*** Begin Patch\n*** Update File: test.py\n*** End Patch"); err == nil {
		t.Fatal("expected error for empty update hunk")
	}
}

func TestSeekSequencePasses(t *testing.T) {
	// Exact
	if idx, ok := seekSequence([]string{"foo", "bar", "baz"}, []string{"bar", "baz"}, 0, false); !ok || idx != 1 {
		t.Fatalf("exact match failed: %d %v", idx, ok)
	}
	// Rstrip
	if idx, ok := seekSequence([]string{"foo   ", "bar\t\t"}, []string{"foo", "bar"}, 0, false); !ok || idx != 0 {
		t.Fatalf("rstrip match failed: %d %v", idx, ok)
	}
	// Trim both
	if idx, ok := seekSequence([]string{"    foo   ", "   bar\t"}, []string{"foo", "bar"}, 0, false); !ok || idx != 0 {
		t.Fatalf("trim match failed: %d %v", idx, ok)
	}
	// Unicode punctuation normalization
	if idx, ok := seekSequence([]string{"say \u201Chello\u201D \u2014 world"}, []string{`say "hello" - world`}, 0, false); !ok || idx != 0 {
		t.Fatalf("unicode match failed: %d %v", idx, ok)
	}
	// Pattern longer than lines
	if _, ok := seekSequence([]string{"one"}, []string{"one", "two"}, 0, false); ok {
		t.Fatal("expected no match when pattern longer than input")
	}
}

func TestCodexFileUpdateSuite(t *testing.T) {
	g, home := newTestGuard(t)

	// 1. Multi-chunk unified diff (test_unified_diff)
	if err := os.WriteFile(filepath.Join(home, "multi.txt"), []byte("foo\nbar\nbaz\nqux\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	res, err := Apply(g, home, "*** Begin Patch\n*** Update File: multi.txt\n@@\n foo\n-bar\n+BAR\n@@\n baz\n-qux\n+QUX\n*** End Patch", false)
	if err != nil {
		t.Fatalf("multi update failed: %v", err)
	}
	got, _ := os.ReadFile(filepath.Join(home, "multi.txt"))
	if string(got) != "foo\nBAR\nbaz\nQUX\n" {
		t.Fatalf("multi content mismatch: %q", string(got))
	}
	wantDiff := "@@ -1,4 +1,4 @@\n foo\n-bar\n+BAR\n baz\n-qux\n+QUX\n"
	if res.Files[0].Diff != wantDiff {
		t.Fatalf("multi diff mismatch:\ngot:\n%s\nwant:\n%s", res.Files[0].Diff, wantDiff)
	}

	// 2. Insert at EOF (test_unified_diff_insert_at_eof)
	if err := os.WriteFile(filepath.Join(home, "insert.txt"), []byte("foo\nbar\nbaz\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	res, err = Apply(g, home, "*** Begin Patch\n*** Update File: insert.txt\n@@\n+quux\n*** End of File\n*** End Patch", false)
	if err != nil {
		t.Fatalf("eof insert failed: %v", err)
	}
	got, _ = os.ReadFile(filepath.Join(home, "insert.txt"))
	if string(got) != "foo\nbar\nbaz\nquux\n" {
		t.Fatalf("eof insert content mismatch: %q", string(got))
	}
	if !strings.Contains(res.Files[0].Diff, "+quux\n") {
		t.Fatalf("expected +quux in diff, got:\n%s", res.Files[0].Diff)
	}

	// 3. Interleaved changes (test_unified_diff_interleaved_changes)
	if err := os.WriteFile(filepath.Join(home, "interleaved.txt"), []byte("a\nb\nc\nd\ne\nf\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	_, err = Apply(g, home, "*** Begin Patch\n*** Update File: interleaved.txt\n@@\n a\n-b\n+B\n@@\n d\n-e\n+E\n@@\n f\n+g\n*** End of File\n*** End Patch", false)
	if err != nil {
		t.Fatalf("interleaved failed: %v", err)
	}
	got, _ = os.ReadFile(filepath.Join(home, "interleaved.txt"))
	if string(got) != "a\nB\nc\nd\nE\nf\ng\n" {
		t.Fatalf("interleaved mismatch: %q", string(got))
	}
}

func TestBOMAndCRLFPreserved(t *testing.T) {
	g, home := newTestGuard(t)
	orig := "\xEF\xBB\xBFusing System;\r\nclass Foo {\r\n    int x = 1;\r\n}\r\n"
	p := filepath.Join(home, "Program.cs")
	if err := os.WriteFile(p, []byte(orig), 0o644); err != nil {
		t.Fatal(err)
	}
	patchText := "*** Begin Patch\n*** Update File: Program.cs\n@@\n-using System;\n+using System.Linq;\n class Foo {\n-    int x = 1;\n+    int x = 2;\n }\n*** End Patch"
	if _, err := Apply(g, home, patchText, false); err != nil {
		t.Fatalf("BOM+CRLF patch failed: %v", err)
	}
	got, _ := os.ReadFile(p)
	want := "\xEF\xBB\xBFusing System.Linq;\r\nclass Foo {\r\n    int x = 2;\r\n}\r\n"
	if string(got) != want {
		t.Fatalf("BOM+CRLF mismatch:\ngot:  %q\nwant: %q", string(got), want)
	}
}

func TestMultiFileAtomicityAndDryRun(t *testing.T) {
	g, home := newTestGuard(t)
	p1 := filepath.Join(home, "f1.txt")
	p2 := filepath.Join(home, "f2.txt")
	_ = os.WriteFile(p1, []byte("alpha\nbeta\n"), 0o644)
	_ = os.WriteFile(p2, []byte("one\ntwo\n"), 0o644)

	// Hunk 2 fails -> f1.txt MUST remain untouched
	badPatch := "*** Begin Patch\n*** Update File: f1.txt\n@@\n-alpha\n+ALPHA\n*** Update File: f2.txt\n@@\n-MISSING\n+NEW\n*** End Patch"
	if _, err := Apply(g, home, badPatch, false); err == nil {
		t.Fatal("expected failure on hunk 2")
	}
	got1, _ := os.ReadFile(p1)
	if string(got1) != "alpha\nbeta\n" {
		t.Fatalf("atomicity violated! f1.txt was modified: %q", string(got1))
	}

	// Dry-run must not modify disk
	goodPatch := "*** Begin Patch\n*** Update File: f1.txt\n@@\n-alpha\n+ALPHA\n*** End Patch"
	res, err := Apply(g, home, goodPatch, true)
	if err != nil || !res.DryRun || len(res.Files) != 1 {
		t.Fatalf("dry-run failed: err=%v res=%+v", err, res)
	}
	got1, _ = os.ReadFile(p1)
	if string(got1) != "alpha\nbeta\n" {
		t.Fatalf("dry-run modified disk: %q", string(got1))
	}
}

func TestPathGuardEnforcement(t *testing.T) {
	g, home := newTestGuard(t)
	// Attempt to escape allowed root
	_, err := Apply(g, home, "*** Begin Patch\n*** Add File: ../../escape.txt\n+bad\n*** End Patch", false)
	var ae *ApplyError
	if !errors.As(err, &ae) || ae.Kind != ErrKindForbidden {
		t.Fatalf("expected ErrKindForbidden for escape, got: %v", err)
	}
	// Attempt to read protected .config/devd
	_ = os.MkdirAll(filepath.Join(home, ".config", "devd"), 0o700)
	_ = os.WriteFile(filepath.Join(home, ".config", "devd", "config.json"), []byte("{}"), 0o600)
	_, err = ReadSlice(g, ReadOptions{CWD: home, Path: ".config/devd/config.json", Start: 1, End: 10, Numbered: true})
	if !errors.As(err, &ae) || ae.Kind != ErrKindForbidden {
		t.Fatalf("expected ErrKindForbidden for protected read, got: %v", err)
	}
}

func TestReadSliceAndBinaryReject(t *testing.T) {
	g, home := newTestGuard(t)
	_ = os.WriteFile(filepath.Join(home, "lines.txt"), []byte("l1\nl2\nl3\nl4\nl5\n"), 0o644)
	r, err := ReadSlice(g, ReadOptions{CWD: home, Path: "lines.txt", Start: 2, End: 4, Numbered: true})
	if err != nil {
		t.Fatalf("ReadSlice failed: %v", err)
	}
	if r.TotalLines != 5 || r.Start != 2 || r.End != 4 || !r.Truncated {
		t.Fatalf("unexpected slice meta: %+v", r)
	}
	if r.Content != "2: l2\n3: l3\n4: l4\n" {
		t.Fatalf("unexpected slice content: %q", r.Content)
	}

	_ = os.WriteFile(filepath.Join(home, "bin.dat"), []byte{0x89, 0x50, 0x00, 0x47}, 0o644)
	if _, err := ReadSlice(g, ReadOptions{CWD: home, Path: "bin.dat", Start: 1, End: 10, Numbered: true}); !errors.Is(err, ErrBinaryFile) {
		t.Fatalf("expected ErrBinaryFile, got: %v", err)
	}
}

func findCodexOracle() string {
	if p := os.Getenv("CODEX_ORACLE_BIN"); p != "" {
		if _, err := os.Stat(p); err == nil {
			return p
		}
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	matches, _ := filepath.Glob(filepath.Join(home, ".nvm/versions/node/*/lib/node_modules/@openai/codex/node_modules/@openai/codex-linux-x64/vendor/x86_64-unknown-linux-musl/bin/codex"))
	if len(matches) > 0 {
		return matches[0]
	}
	return ""
}

// TestDifferentialAgainstCodexBinary compares our pure-Go Apply byte-for-byte
// against the official Rust codex --codex-run-as-apply-patch binary when present.
func TestDifferentialAgainstCodexBinary(t *testing.T) {
	oracle := findCodexOracle()
	if oracle == "" {
		t.Skip("codex oracle binary not found on host")
	}

	cases := []struct {
		name      string
		setup     map[string]string
		patch     string
		wantError bool
	}{
		{
			name:  "add_update_move_delete",
			setup: map[string]string{"old.txt": "hello\nworld\n", "drop.txt": "bye\n"},
			patch: "*** Begin Patch\n*** Add File: new.txt\n+created\n+line2\n*** Update File: old.txt\n*** Move to: sub/renamed.txt\n@@\n hello\n-world\n+codex\n*** Delete File: drop.txt\n*** End Patch",
		},
		{
			name:  "context_header_and_multi_hunk",
			setup: map[string]string{"app.go": "package p\n\nfunc A() {\n\tx := 1\n}\n\nfunc B() {\n\tx := 1\n}\n"},
			patch: "*** Begin Patch\n*** Update File: app.go\n@@ func B() {\n-\tx := 1\n+\tx := 2\n*** End Patch",
		},
		{
			name:  "crlf_and_mixed_endings",
			setup: map[string]string{"win.txt": "a\r\nb\r\nc\r\n"},
			patch: "*** Begin Patch\n*** Update File: win.txt\n@@\n a\n-b\n+B\n c\n*** End Patch",
		},
		{
			name:  "trailing_whitespace_and_unicode_punct",
			setup: map[string]string{"doc.md": "title\nsay \u201Chi\u201D \u2014 ok   \nend\n"},
			patch: "*** Begin Patch\n*** Update File: doc.md\n@@\n title\n-say \"hi\" - ok\n+say \"hello\" - ok\n end\n*** End Patch",
		},
		{
			name:  "eof_insert",
			setup: map[string]string{"tail.txt": "one\ntwo\n"},
			patch: "*** Begin Patch\n*** Update File: tail.txt\n@@\n two\n+three\n*** End of File\n*** End Patch",
		},
		{
			name:      "mismatch_fails",
			setup:     map[string]string{"x.txt": "aaa\nbbb\n"},
			patch:     "*** Begin Patch\n*** Update File: x.txt\n@@\n-ccc\n+ddd\n*** End Patch",
			wantError: true,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			dirGo := t.TempDir()
			dirRs := t.TempDir()
			for rel, content := range tc.setup {
				for _, d := range []string{dirGo, dirRs} {
					fp := filepath.Join(d, filepath.FromSlash(rel))
					_ = os.MkdirAll(filepath.Dir(fp), 0o755)
					_ = os.WriteFile(fp, []byte(content), 0o644)
				}
			}

			g, err := pathguard.New(dirGo, []string{dirGo})
			if err != nil {
				t.Fatal(err)
			}
			_, goErr := Apply(g, dirGo, tc.patch, false)

			cmd := exec.Command(oracle, "--codex-run-as-apply-patch", tc.patch)
			cmd.Dir = dirRs
			cmd.Env = append(os.Environ(), "CODEX_APPLY_PATCH_PRESERVE_LINE_ENDINGS=1")
			rsOut, rsErr := cmd.CombinedOutput()

			if (goErr != nil) != (rsErr != nil) {
				t.Fatalf("error mismatch: goErr=%v, rsErr=%v (out=%s)", goErr, rsErr, string(rsOut))
			}
			if tc.wantError {
				if goErr == nil {
					t.Fatal("expected error but both succeeded")
				}
				return
			}

			goTree := snapshotTree(t, dirGo)
			rsTree := snapshotTree(t, dirRs)
			if len(goTree) != len(rsTree) {
				t.Fatalf("file count mismatch:\ngo=%v\nrs=%v", goTree, rsTree)
			}
			for rel, rsBytes := range rsTree {
				goBytes, ok := goTree[rel]
				if !ok {
					t.Fatalf("missing file %s in Go output", rel)
				}
				// Older host codex binaries predate CRLF preservation; allow LF-normalized
				// comparison only when Go preserved CRLF and host oracle downgraded it.
				if goBytes != rsBytes && strings.ReplaceAll(goBytes, "\r\n", "\n") != rsBytes {
					t.Fatalf("byte mismatch in %s:\ngo: %q\nrs: %q", rel, goBytes, rsBytes)
				}
			}
		})
	}
}

func snapshotTree(t *testing.T, root string) map[string]string {
	t.Helper()
	out := map[string]string{}
	err := filepath.Walk(root, func(p string, info os.FileInfo, err error) error {
		if err != nil || info.IsDir() {
			return err
		}
		rel, _ := filepath.Rel(root, p)
		raw, rerr := os.ReadFile(p)
		if rerr != nil {
			return rerr
		}
		out[filepath.ToSlash(rel)] = string(raw)
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	return out
}
