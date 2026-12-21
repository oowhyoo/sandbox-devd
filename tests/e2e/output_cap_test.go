package e2e_test

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

func TestOutputCapSpillReadbackAndNoTrunc(t *testing.T) {
	env := setupRunEnv(t)

	// 1. Small stdout (<= 16 KiB) streams untouched.
	smallOut, smallErr, smallCode := env.runDevctl(nil, "--", "python3", "-c", "import sys; sys.stdout.write('A'*16384)")
	if smallCode != 0 || len(smallErr) != 0 || len(smallOut) != 16384 {
		t.Fatalf("small run failed: code=%d len=%d err=%q", smallCode, len(smallOut), string(smallErr))
	}

	// 2. Oversized stdout (> 16 KiB) with non-zero exit code preserves exit code,
	// emits head+tail+hint, and spill file is readable via /v1/read even though
	// allowed_roots excludes /tmp.
	pyGen := "import sys; sys.stdout.write(''.join(f'row-{i:05d}-' + 'x'*50 + '\\n' for i in range(600))); sys.exit(23)"
	capOut, capErr, capCode := env.runDevctl(nil, "--", "python3", "-c", pyGen)
	if capCode != 23 {
		t.Fatalf("want exit code 23, got %d (stderr=%q)", capCode, string(capErr))
	}
	capStr := string(capOut)
	if !strings.Contains(capStr, "row-00000-") || !strings.Contains(capStr, "row-00599-") {
		t.Fatalf("capped output missing head or tail marker")
	}
	re := regexp.MustCompile(`devctl read_file ([^\s\]]+)`)
	m := re.FindStringSubmatch(capStr)
	if len(m) != 2 {
		t.Fatalf("capped output missing spill hint: %q", capStr)
	}
	spillPath := m[1]
	if len(capOut) >= 30000 {
		t.Fatalf("expected capped output much smaller than full output, got %d bytes", len(capOut))
	}

	// Read back spill file through devctl read_file (GET /v1/read handler).
	readOut, readErr, readCode := env.runDevctl(nil, "read_file", spillPath, "--start-line", "1", "--end-line", "5")
	if readCode != 0 || !strings.Contains(string(readOut), "row-00000-") {
		t.Fatalf("read_file spill failed: code=%d out=%q err=%q", readCode, string(readOut), string(readErr))
	}

	// Audit log must record truncated=true and spill_bytes for the capped run.
	auditRaw, err := os.ReadFile(filepath.Join(env.homeDir, ".local", "share", "devd", "audit.jsonl"))
	if err != nil {
		t.Fatalf("read audit.jsonl: %v", err)
	}
	if !strings.Contains(string(auditRaw), `"truncated":true`) || !strings.Contains(string(auditRaw), `"spill_bytes":`) {
		t.Fatalf("expected truncated/spill_bytes in audit.jsonl:\n%s", string(auditRaw))
	}

	// Writes to spill dir must remain blocked (403).
	_, writeErr, writeCode := env.runDevctl(nil, "write_file", spillPath+".evil", "--content", "nope")
	if writeCode == 0 || (!strings.Contains(string(writeErr), "outside allowed workspace roots") && !strings.Contains(string(writeErr), "protected") && !strings.Contains(string(writeErr), "403")) {
		t.Fatalf("expected blocked write to spill dir, got code=%d err=%q", writeCode, string(writeErr))
	}

	// 3. --no-trunc returns full stdout verbatim.
	fullOut, fullErr, fullCode := env.runDevctl(nil, "--no-trunc", "--", "python3", "-c", pyGen)
	if fullCode != 23 || len(fullErr) != 0 {
		t.Fatalf("--no-trunc failed: code=%d err=%q", fullCode, string(fullErr))
	}
	if !bytes.Contains(fullOut, []byte("row-00300-")) {
		t.Fatalf("--no-trunc output missing middle row (len=%d)", len(fullOut))
	}
	if strings.Contains(string(fullOut), "devctl read_file ") {
		t.Fatalf("--no-trunc output should not contain spill hint")
	}
}

func TestAutoArgvDispatchAuditOps(t *testing.T) {
	env := setupRunEnv(t)

	out1, err1, code1 := env.runDevctl(nil, "echo", "hello-argv")
	if code1 != 0 || strings.TrimSpace(string(out1)) != "hello-argv" || len(err1) != 0 {
		t.Fatalf("auto-argv run failed: code=%d out=%q err=%q", code1, string(out1), string(err1))
	}
	out2, err2, code2 := env.runDevctl(nil, "printf 'shell-ok'")
	if code2 != 0 || string(out2) != "shell-ok" || len(err2) != 0 {
		t.Fatalf("single quoted shell run failed: code=%d out=%q err=%q", code2, string(out2), string(err2))
	}

	auditPath := filepath.Join(env.homeDir, ".local", "share", "devd", "audit.jsonl")
	raw, err := os.ReadFile(auditPath)
	if err != nil {
		t.Fatalf("read audit.jsonl: %v", err)
	}
	var ops []string
	for _, line := range strings.Split(strings.TrimSpace(string(raw)), "\n") {
		if line == "" {
			continue
		}
		var ev struct {
			Op string `json:"op"`
		}
		if json.Unmarshal([]byte(line), &ev) == nil {
			ops = append(ops, ev.Op)
		}
	}
	hasArgv, hasShell := false, false
	for _, op := range ops {
		if op == "run-argv" {
			hasArgv = true
		}
		if op == "run-shell" {
			hasShell = true
		}
	}
	if !hasArgv || !hasShell {
		t.Fatalf("expected both run-argv and run-shell in audit ops, got %v", ops)
	}
}
