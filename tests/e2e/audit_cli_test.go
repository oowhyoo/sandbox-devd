package e2e_test

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"devd/internal/audit"
)

func TestDevdAuditCLIAnalyticsAndGautoJoin(t *testing.T) {
	bin := buildDevdBinary(t)
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	gautoPath := filepath.Join(dir, "events.jsonl")
	shimsDir := filepath.Join(dir, "shims")
	if err := os.MkdirAll(shimsDir, 0o755); err != nil {
		t.Fatalf("mkdir shims: %v", err)
	}
	_ = os.WriteFile(filepath.Join(shimsDir, "win-ps"), []byte("#!/bin/sh\n"), 0o755)
	_ = os.WriteFile(filepath.Join(shimsDir, "unused-shim"), []byte("#!/bin/sh\n"), 0o755)

	auditLines := []string{
		`{"ts":"2026-12-12T10:00:00Z","sid":"aaaa1111bbbb2222","seq":1,"cver":"0.3.0+abc","sver":"0.3.0+abc","tag":"exp","op":"run-shell","cwd":"/repo","cmd_head":"cat docs/nodes.md","tools":["cat"],"context_docs":["nodes.md"],"http_status":200,"exit_code":0,"dur_ms":200}`,
		`{"ts":"2026-12-12T10:00:05Z","sid":"aaaa1111bbbb2222","seq":2,"cver":"0.3.0+abc","sver":"0.3.0+abc","tag":"exp","op":"run-shell","cwd":"/repo","cmd_head":"win-ps whoami","tools":["win-ps"],"http_status":200,"exit_code":0,"dur_ms":500}`,
		`{"ts":"2026-12-12T10:00:10Z","sid":"aaaa1111bbbb2222","seq":3,"cver":"0.3.0+abc","sver":"0.3.0+abc","tag":"exp","op":"run-shell","cwd":"/repo","cmd_head":"ls","tools":["ls"],"http_status":200,"exit_code":0,"dur_ms":300}`,
		`{"ts":"2026-12-12T10:00:15Z","sid":"aaaa1111bbbb2222","seq":4,"cver":"0.3.0+abc","sver":"0.3.0+abc","tag":"exp","op":"run-shell","cwd":"/repo","cmd_head":"pwd","tools":["pwd"],"http_status":200,"exit_code":0,"dur_ms":100}`,
		`{"ts":"2026-12-12T10:01:00Z","sid":"cccc3333dddd4444","seq":1,"cver":"0.3.0+abc","sver":"0.3.0+abc","tag":"exp","retries":1,"op":"run-shell","legacy_exec":true,"cwd":"/app","cmd_head":"ssh win powershell","tools":["ssh"],"anti_patterns":["legacy_exec","raw_ssh_powershell"],"http_status":200,"exit_code":1,"dur_ms":800}`,
		`{"ts":"2026-12-12T10:01:20Z","sid":"cccc3333dddd4444","seq":2,"cver":"0.3.0+abc","sver":"0.3.0+abc","tag":"exp","op":"run-shell","cwd":"/app","cmd_head":"ssh win dir","tools":["ssh"],"http_status":200,"exit_code":0,"dur_ms":400}`,
		`{"ts":"2026-12-12T10:02:00Z","sid":"cccc3333dddd4444","seq":3,"cver":"0.3.0+abc","sver":"0.3.0+abc","tag":"exp","op":"job-logs","http_status":200,"exit_code":0,"dur_ms":50}`,
		`{"ts":"2026-12-12T10:02:02Z","sid":"cccc3333dddd4444","seq":4,"cver":"0.3.0+abc","sver":"0.3.0+abc","tag":"exp","op":"job-logs","http_status":200,"exit_code":0,"dur_ms":50}`,
		`{"ts":"2026-12-12T10:02:04Z","sid":"cccc3333dddd4444","seq":5,"cver":"0.3.0+abc","sver":"0.3.0+abc","tag":"exp","op":"job-logs","http_status":200,"exit_code":0,"dur_ms":50}`,
		`{not-valid-json`,
	}
	_ = os.WriteFile(logPath, []byte(joinLines(auditLines)), 0o600)

	gautoLines := []string{
		`{"ts":"2026-12-12T10:00:02Z","event":"auto_approved","tab_url":"https://gemini.google.com/app/aaaa1111bbbb2222"}`,
		`{"ts":"2026-12-12T10:00:08Z","event":"auto_approved","tab_url":"https://gemini.google.com/app/aaaa1111bbbb2222"}`,
		`{"ts":"2026-12-12T10:01:05Z","event":"remote_stall_refreshed","sid":"cccc3333dddd4444"}`,
	}
	_ = os.WriteFile(gautoPath, []byte(joinLines(gautoLines)), 0o600)

	out, err := exec.Command(bin, "audit", "--log", logPath, "--join-gauto", gautoPath, "--shims-dir", shimsDir, "--json").CombinedOutput()
	if err != nil {
		t.Fatalf("devd audit --json failed: %v\n%s", err, string(out))
	}
	var rep audit.Report
	if err := json.Unmarshal(out, &rep); err != nil {
		t.Fatalf("unmarshal audit report: %v\n%s", err, string(out))
	}
	if rep.TotalEvents != 9 || rep.SkippedLines != 1 {
		t.Fatalf("unexpected totals: events=%d skipped=%d", rep.TotalEvents, rep.SkippedLines)
	}
	if len(rep.Versions) != 1 || rep.Versions[0].AutoApproved != 2 || rep.Versions[0].RemoteStallRefreshed != 1 || rep.Versions[0].Failovers != 1 {
		t.Fatalf("unexpected version metrics: %+v", rep.Versions)
	}
	if rep.FrictionRetries.Count != 1 {
		t.Fatalf("expected 1 retry cluster, got %+v", rep.FrictionRetries)
	}
	if len(rep.FrictionFragmentation.ProbeBursts) != 1 || len(rep.FrictionFragmentation.JobPollLoops) != 1 {
		t.Fatalf("expected 1 probe burst and 1 job poll loop, got %+v", rep.FrictionFragmentation)
	}
	if rep.ProgressiveCompliance.CrossNodeSessions != 2 || rep.ProgressiveCompliance.CompliantSessions != 1 || rep.ProgressiveCompliance.SkippedSessions != 1 {
		t.Fatalf("unexpected progressive compliance: %+v", rep.ProgressiveCompliance)
	}
	if len(rep.Redundancy.ZeroHitShims) != 1 || rep.Redundancy.ZeroHitShims[0] != "unused-shim" {
		t.Fatalf("expected unused-shim in zero_hit_shims, got %+v", rep.Redundancy.ZeroHitShims)
	}

	// Missing events.jsonl still succeeds cleanly in text mode
	txtOut, err := exec.Command(bin, "audit", "--log", logPath, "--join-gauto", filepath.Join(dir, "missing.jsonl")).CombinedOutput()
	if err != nil || len(txtOut) == 0 {
		t.Fatalf("devd audit without gauto failed: %v\n%s", err, string(txtOut))
	}
}

func joinLines(lines []string) string {
	out := ""
	for _, l := range lines {
		out += l + "\n"
	}
	return out
}
