package main

import (
	"bytes"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"devd/internal/audit"
)

func TestParseAuditSince(t *testing.T) {
	tests := []struct {
		name    string
		raw     string
		want    time.Duration
		wantErr bool
	}{
		{name: "empty", raw: "", want: 0},
		{name: "whitespace", raw: "   ", want: 0},
		{name: "valid hours", raw: "24h", want: 24 * time.Hour},
		{name: "valid hours trimmed", raw: "  12h  ", want: 12 * time.Hour},
		{name: "valid composite duration", raw: "1h30m", want: 90 * time.Minute},
		{name: "valid one day", raw: "1d", want: 24 * time.Hour},
		{name: "valid multiple days", raw: "7d", want: 7 * 24 * time.Hour},
		{name: "valid days trimmed", raw: "  3d  ", want: 3 * 24 * time.Hour},
		{name: "zero raw", raw: "0", wantErr: true},
		{name: "zero hours", raw: "0h", wantErr: true},
		{name: "zero days", raw: "0d", wantErr: true},
		{name: "negative hours", raw: "-1h", wantErr: true},
		{name: "negative days", raw: "-2d", wantErr: true},
		{name: "malformed text", raw: "abc", wantErr: true},
		{name: "malformed fractional days", raw: "1.5d", wantErr: true},
		{name: "malformed bare d", raw: "d", wantErr: true},
		{name: "malformed unit", raw: "10x", wantErr: true},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, err := parseAuditSince(tc.raw)
			if tc.wantErr {
				if err == nil {
					t.Fatalf("parseAuditSince(%q) = %v, want error", tc.raw, got)
				}
				return
			}
			if err != nil {
				t.Fatalf("parseAuditSince(%q) unexpected error: %v", tc.raw, err)
			}
			if got != tc.want {
				t.Fatalf("parseAuditSince(%q) = %v, want %v", tc.raw, got, tc.want)
			}
		})
	}
}

func TestRunAuditFlagErrors(t *testing.T) {
	tests := []struct {
		name string
		args []string
	}{
		{name: "unknown flag", args: []string{"--unknown-flag"}},
		{name: "missing flag value", args: []string{"--log"}},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if err := runAudit(tc.args); err == nil {
				t.Fatalf("runAudit(%v) expected error, got nil", tc.args)
			}
		})
	}
}

func TestRunAuditInvalidSince(t *testing.T) {
	for _, since := range []string{"0d", "-5h", "bogus"} {
		t.Run(since, func(t *testing.T) {
			err := runAudit([]string{"--since", since})
			if err == nil {
				t.Fatalf("runAudit(--since %q) expected error, got nil", since)
			}
			if !strings.Contains(err.Error(), "invalid --since duration") {
				t.Fatalf("runAudit(--since %q) error = %q, want invalid --since duration", since, err.Error())
			}
		})
	}
}

func captureStdout(t *testing.T, fn func() error) string {
	t.Helper()
	orig := os.Stdout
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatalf("os.Pipe: %v", err)
	}
	os.Stdout = w
	defer func() {
		os.Stdout = orig
	}()

	var buf bytes.Buffer
	done := make(chan struct{})
	go func() {
		_, _ = io.Copy(&buf, r)
		close(done)
	}()

	runErr := fn()
	if err := w.Close(); err != nil {
		t.Fatalf("close write pipe: %v", err)
	}
	<-done
	if err := r.Close(); err != nil {
		t.Fatalf("close read pipe: %v", err)
	}
	if runErr != nil {
		t.Fatalf("runAudit failed: %v", runErr)
	}
	return buf.String()
}

func writeTempAuditLog(t *testing.T) string {
	t.Helper()
	now := time.Now().UTC()
	events := []audit.Event{
		{
			TS:         now.Add(-1 * time.Hour).Format(time.RFC3339),
			SID:        "sess-recent",
			Seq:        1,
			CVer:       "1.0.0",
			SVer:       "1.0.0",
			Op:         "exec",
			HTTPStatus: 200,
			DurMS:      42,
		},
		{
			TS:         now.Add(-72 * time.Hour).Format(time.RFC3339),
			SID:        "sess-old",
			Seq:        1,
			CVer:       "1.0.0",
			SVer:       "1.0.0",
			Op:         "read_file",
			HTTPStatus: 200,
			DurMS:      15,
		},
	}

	var b strings.Builder
	for _, ev := range events {
		line, err := json.Marshal(ev)
		if err != nil {
			t.Fatalf("marshal event: %v", err)
		}
		b.Write(line)
		b.WriteByte('\n')
	}

	logPath := filepath.Join(t.TempDir(), "audit.jsonl")
	if err := os.WriteFile(logPath, []byte(b.String()), 0o600); err != nil {
		t.Fatalf("write audit log: %v", err)
	}
	return logPath
}

func TestRunAuditOutput(t *testing.T) {
	logPath := writeTempAuditLog(t)

	t.Run("json all", func(t *testing.T) {
		out := captureStdout(t, func() error {
			return runAudit([]string{"--log", logPath, "--json"})
		})
		var rep audit.Report
		if err := json.Unmarshal([]byte(out), &rep); err != nil {
			t.Fatalf("unmarshal JSON output: %v\noutput:\n%s", err, out)
		}
		if rep.TotalEvents != 2 {
			t.Fatalf("TotalEvents = %d, want 2", rep.TotalEvents)
		}
		if rep.SkippedLines != 0 {
			t.Fatalf("SkippedLines = %d, want 0", rep.SkippedLines)
		}
	})

	t.Run("json with since filter", func(t *testing.T) {
		out := captureStdout(t, func() error {
			return runAudit([]string{"--log", logPath, "--since", "24h", "--json"})
		})
		var rep audit.Report
		if err := json.Unmarshal([]byte(out), &rep); err != nil {
			t.Fatalf("unmarshal JSON output: %v\noutput:\n%s", err, out)
		}
		if rep.TotalEvents != 1 {
			t.Fatalf("TotalEvents = %d, want 1", rep.TotalEvents)
		}
	})

	t.Run("text output", func(t *testing.T) {
		out := captureStdout(t, func() error {
			return runAudit([]string{"--log", logPath})
		})
		for _, want := range []string{"events=2 skipped_lines=0", "[versions]", "[friction_retries]", "[output_cap]"} {
			if !strings.Contains(out, want) {
				t.Fatalf("text output missing %q:\n%s", want, out)
			}
		}
	})
}
