package e2e_test

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestPatchAndReadE2E(t *testing.T) {
	env := setupRunEnv(t)

	projDir := filepath.Join(env.homeDir, "proj")
	if err := os.MkdirAll(projDir, 0o755); err != nil {
		t.Fatal(err)
	}
	targetFile := filepath.Join(projDir, "demo.txt")
	if err := os.WriteFile(targetFile, []byte("line1\nline2\nline3\nline4\n"), 0o644); err != nil {
		t.Fatal(err)
	}

	// 1. devctl -C proj read demo.txt --lines 2:3
	out, stderr, code := env.runDevctl(nil, "-C", projDir, "read", "demo.txt", "--lines", "2:3")
	if code != 0 {
		t.Fatalf("devctl read failed: code=%d stderr=%s", code, stderr)
	}
	if !strings.Contains(string(out), "[demo.txt lines 2-3/4 [truncated]]") || !strings.Contains(string(out), "2: line2\n3: line3\n") {
		t.Fatalf("unexpected read output:\n%s", out)
	}

	// 2. Write local patch file and run --dry-run
	patchFile := filepath.Join(t.TempDir(), "edit.patch")
	patchBody := "*** Begin Patch\n*** Update File: demo.txt\n@@\n line1\n-line2\n+LINE2_SECRET_MARKER\n line3\n*** End Patch\n"
	if err := os.WriteFile(patchFile, []byte(patchBody), 0o644); err != nil {
		t.Fatal(err)
	}

	out, stderr, code = env.runDevctl(nil, "-C", projDir, "patch", "-f", patchFile, "--dry-run")
	if code != 0 {
		t.Fatalf("devctl patch --dry-run failed: code=%d stderr=%s", code, stderr)
	}
	if !strings.Contains(string(out), "[dry-run] M demo.txt") || !strings.Contains(string(out), "+LINE2_SECRET_MARKER") {
		t.Fatalf("unexpected dry-run output:\n%s", out)
	}
	afterDry, _ := os.ReadFile(targetFile)
	if string(afterDry) != "line1\nline2\nline3\nline4\n" {
		t.Fatalf("dry-run mutated target file: %q", string(afterDry))
	}

	// 3. Apply for real via -f
	out, stderr, code = env.runDevctl(nil, "-C", projDir, "patch", "-f", patchFile)
	if code != 0 {
		t.Fatalf("devctl patch failed: code=%d stderr=%s", code, stderr)
	}
	if !strings.Contains(string(out), "M demo.txt") {
		t.Fatalf("unexpected patch output:\n%s", out)
	}
	afterApply, _ := os.ReadFile(targetFile)
	if string(afterApply) != "line1\nLINE2_SECRET_MARKER\nline3\nline4\n" {
		t.Fatalf("unexpected file content after apply: %q", string(afterApply))
	}

	// 4. Verify pathguard rejects escape
	escapePatch := filepath.Join(t.TempDir(), "escape.patch")
	_ = os.WriteFile(escapePatch, []byte("*** Begin Patch\n*** Add File: ../../outside.txt\n+x\n*** End Patch\n"), 0o644)
	_, stderr, code = env.runDevctl(nil, "-C", projDir, "patch", "-f", escapePatch)
	if code == 0 || !strings.Contains(string(stderr), "outside") {
		t.Fatalf("expected pathguard rejection, got code=%d stderr=%s", code, stderr)
	}

	// 5. Verify audit.jsonl logged op="patch" and op="read" with ZERO raw patch body leakage
	auditRaw, err := os.ReadFile(filepath.Join(env.homeDir, ".local", "share", "devd", "audit.jsonl"))
	if err != nil {
		t.Fatalf("read audit.jsonl: %v", err)
	}
	auditText := string(auditRaw)
	if !strings.Contains(auditText, `"op":"read"`) || !strings.Contains(auditText, `"op":"patch"`) {
		t.Fatalf("expected op=read and op=patch in audit.jsonl:\n%s", auditText)
	}
	if strings.Contains(auditText, "LINE2_SECRET_MARKER") {
		t.Fatalf("audit.jsonl leaked raw patch body!\n%s", auditText)
	}
}
