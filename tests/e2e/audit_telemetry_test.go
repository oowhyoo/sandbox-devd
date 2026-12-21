package e2e_test

import (
	"bytes"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

type auditEvent struct {
	RecordKind   string   `json:"record_kind"`
	SID          string   `json:"sid"`
	Seq          int      `json:"seq"`
	CVer         string   `json:"cver"`
	SVer         string   `json:"sver"`
	Tag          string   `json:"tag"`
	EP           string   `json:"ep"`
	Retries      int      `json:"retries"`
	Op           string   `json:"op"`
	LegacyExec   bool     `json:"legacy_exec"`
	CmdHead      string   `json:"cmd_head"`
	Tools        []string `json:"tools"`
	ContextDocs  []string `json:"context_docs"`
	AntiPatterns []string `json:"anti_patterns"`
	ExitCode     int      `json:"exit_code"`
}

func readAuditEvents(t *testing.T, logPath string) []auditEvent {
	t.Helper()
	raw, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read audit log %s: %v", logPath, err)
	}
	var out []auditEvent
	for _, line := range strings.Split(strings.TrimSpace(string(raw)), "\n") {
		if strings.TrimSpace(line) == "" {
			continue
		}
		var ev auditEvent
		if err := json.Unmarshal([]byte(line), &ev); err != nil {
			t.Fatalf("invalid audit json line %q: %v", line, err)
		}
		out = append(out, ev)
	}
	return out
}

func TestTransparentTelemetryRedactionLegacyExecAndRotation(t *testing.T) {
	env := setupRunEnv(t)
	auditPath := filepath.Join(env.homeDir, ".local", "share", "devd", "audit.jsonl")

	// Create synthetic sandbox working directory /working_dir/c_deadbeefcafe1234
	cacheDir := t.TempDir()
	workDir := filepath.Join(t.TempDir(), "working_dir", "c_deadbeefcafe1234")
	if err := os.MkdirAll(workDir, 0o755); err != nil {
		t.Fatalf("mkdir workDir: %v", err)
	}

	runInWorkDir := func(extraEnv []string, args ...string) (string, string, int) {
		cmd := exec.Command(env.devctl, args...)
		cmd.Dir = workDir
		cmd.Env = append(append([]string{}, env.clientEnv...), append([]string{"XDG_CACHE_HOME=" + cacheDir}, extraEnv...)...)
		var outBuf, errBuf bytes.Buffer
		cmd.Stdout = &outBuf
		cmd.Stderr = &errBuf
		err := cmd.Run()
		code := 0
		if err != nil {
			if ee, ok := err.(*exec.ExitError); ok {
				code = ee.ExitCode()
			} else {
				code = -1
			}
		}
		return outBuf.String(), errBuf.String(), code
	}

	// 1. Explicit status records op=status with sid and clean stdout
	stOut, stErr, stCode := runInWorkDir([]string{"DEVCTL_TAG=v03-test"}, "status")
	if stCode != 0 || !strings.HasPrefix(stOut, "ok=true ") {
		t.Fatalf("status failed: code=%d out=%q err=%q", stCode, stOut, stErr)
	}

	// 2. Shell command with secret in CLI args is redacted in cmd_head, stdout stays identical
	secOut, secErr, secCode := runInWorkDir(nil, "echo ok # Bearer supersecret123 dvk1_abcdef012345 API_KEY=myval")
	if secCode != 0 || strings.TrimSpace(secOut) != "ok" {
		t.Fatalf("secret cmd failed: code=%d out=%q err=%q", secCode, secOut, secErr)
	}

	// 3. Legacy 'devctl exec -- echo hi' runs transparently and records legacy_exec=true
	legOut, legErr, legCode := runInWorkDir(nil, "exec", "--", "echo", "legacy-ok")
	if legCode != 0 || strings.TrimSpace(legOut) != "legacy-ok" {
		t.Fatalf("legacy exec failed: code=%d out=%q err=%q", legCode, legOut, legErr)
	}

	allEvents := readAuditEvents(t, auditPath)
	var events []auditEvent
	for _, ev := range allEvents {
		if ev.RecordKind == "" {
			events = append(events, ev)
		}
	}
	if len(events) != 3 {
		t.Fatalf("expected exactly 3 server audit events (keepalives suppressed), got %d (total=%d): %+v", len(events), len(allEvents), events)
	}
	if events[0].Op != "status" || events[0].SID != "deadbeefcafe1234" || events[0].Tag != "v03-test" || events[0].EP == "" {
		t.Fatalf("unexpected status audit event: %+v", events[0])
	}
	if events[1].Seq <= events[0].Seq {
		t.Fatalf("expected monotonic seq, got %d then %d", events[0].Seq, events[1].Seq)
	}
	if strings.Contains(events[1].CmdHead, "supersecret123") || strings.Contains(events[1].CmdHead, "dvk1_abcdef012345") || strings.Contains(events[1].CmdHead, "myval") {
		t.Fatalf("secret leaked into audit cmd_head: %q", events[1].CmdHead)
	}
	if !strings.Contains(events[1].CmdHead, "[REDACTED]") {
		t.Fatalf("expected [REDACTED] in cmd_head: %q", events[1].CmdHead)
	}
	if !events[2].LegacyExec || events[2].Op != "run-argv" {
		t.Fatalf("expected legacy_exec=true and op=run-argv, got %+v", events[2])
	}
	foundLegacy := false
	for _, ap := range events[2].AntiPatterns {
		if ap == "legacy_exec" {
			foundLegacy = true
		}
	}
	if !foundLegacy {
		t.Fatalf("expected legacy_exec in anti_patterns, got %v", events[2].AntiPatterns)
	}
}
