package audit

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestUnreachableFailuresReportAndIsolation(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	lines := []string{
		`{"ts":"2026-12-20T10:00:00Z","sid":"s1","cver":"0.5.0","sver":"0.5.0","op":"run-shell","http_status":200,"exit_code":0,"dur_ms":100}`,
		`{"ts":"2026-12-20T10:00:01Z","sid":"s1","cver":"0.5.0","sver":"0.5.0","op":"run-shell","http_status":200,"exit_code":1,"dur_ms":200}`,
		`{"ts":"2026-12-20T10:00:02Z","sid":"s1","cver":"0.5.0","sver":"0.5.0","op":"patch","record_kind":"client_failure","err_cat":"retired_cmd","client_dur_ms":3}`,
		`{"ts":"2026-12-20T10:00:03Z","sid":"s1","cver":"0.5.0","sver":"0.5.0","op":"run-shell","record_kind":"client_failure","err_cat":"network","client_dur_ms":1500}`,
		`{"ts":"2026-12-20T10:00:04Z","sid":"s1","cver":"0.5.0","sver":"0.5.0","op":"run-shell","record_kind":"client_failure","err_cat":"network","client_dur_ms":1600}`,
		`{"ts":"2026-12-20T10:00:05Z","sid":"s1","cver":"0.5.0","sver":"0.5.0","op":"status","record_kind":"client_failure","err_cat":"cli_typo","client_dur_ms":2}`,
	}
	if err := os.WriteFile(logPath, []byte(strings.Join(lines, "\n")+"\n"), 0o600); err != nil {
		t.Fatalf("write audit log: %v", err)
	}

	rep, err := Analyze(AnalyzeOptions{LogPath: logPath, Now: time.Date(2026, 12, 20, 11, 0, 0, 0, time.UTC)})
	if err != nil {
		t.Fatalf("Analyze: %v", err)
	}
	if rep.TotalEvents != 2 {
		t.Fatalf("TotalEvents = %d, want 2 (client_failure must be isolated)", rep.TotalEvents)
	}
	if len(rep.Versions) != 1 || rep.Versions[0].Calls != 2 || rep.Versions[0].Errors != 1 {
		t.Fatalf("version metrics polluted by client_failure: %+v", rep.Versions)
	}
	uf := rep.Observability.UnreachableFailures
	if uf.Total != 4 {
		t.Fatalf("UnreachableFailures.Total = %d, want 4", uf.Total)
	}
	if uf.ErrCounts["network"] != 2 || uf.ErrCounts["retired_cmd"] != 1 || uf.ErrCounts["cli_typo"] != 1 {
		t.Fatalf("unexpected ErrCounts: %+v", uf.ErrCounts)
	}
	txt := formatObservabilityText(rep.Observability)
	if !strings.Contains(txt, "unreachable_failures (sampled lower bound)=4") {
		t.Fatalf("expected unreachable_failures line in text output:\n%s", txt)
	}
	if !strings.Contains(txt, "network:2") {
		t.Fatalf("expected top cause network:2 in text output:\n%s", txt)
	}
}
