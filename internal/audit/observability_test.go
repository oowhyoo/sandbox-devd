package audit_test

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"devd/internal/audit"
)

func TestRecordAuthDeniedAndReportIsolation(t *testing.T) {
	logPath := filepath.Join(t.TempDir(), "audit.jsonl")
	rec := audit.NewRecorder(logPath, "0.4.0+test")

	// Seed 2 server events: 1 ok, 1 error => error rate 0.50
	rec.Append(audit.Event{
		TS:         "2026-12-22T01:00:00Z",
		SID:        "sess1111",
		Seq:        1,
		CVer:       "0.4.0+test",
		SVer:       "0.4.0+test",
		Op:         "run-shell",
		HTTPStatus: 200,
		ExitCode:   0,
		DurMS:      100,
	})
	rec.Append(audit.Event{
		TS:         "2026-12-22T01:00:01Z",
		SID:        "sess1111",
		Seq:        2,
		CVer:       "0.4.0+test",
		SVer:       "0.4.0+test",
		Op:         "run-shell",
		HTTPStatus: 200,
		ExitCode:   1,
		DurMS:      200,
	})

	// Before any auth_denied events, text output must omit [observability]
	baseRep, err := audit.Analyze(audit.AnalyzeOptions{LogPath: logPath, Now: time.Date(2026, 12, 22, 2, 0, 0, 0, time.UTC)})
	if err != nil {
		t.Fatalf("analyze base: %v", err)
	}
	if baseRep.Observability.AuthDenied != 0 {
		t.Fatalf("expected 0 auth_denied, got %d", baseRep.Observability.AuthDenied)
	}
	if txt := audit.FormatReportText(baseRep); strings.Contains(txt, "[observability]") {
		t.Fatalf("text report should omit [observability] when auth_denied == 0, got:\n%s", txt)
	}
	rawJSON, err := json.Marshal(baseRep)
	if err != nil {
		t.Fatalf("marshal base report: %v", err)
	}
	if !strings.Contains(string(rawJSON), `"auth_denied":0`) {
		t.Fatalf("json report must always include auth_denied, got: %s", string(rawJSON))
	}

	// Emit auth_denied events including an invalid reason/path/ip to verify sanitization
	rec.RecordAuthDenied(401, "missing_bearer", "/v1/runs", "203.0.113.10")
	rec.RecordAuthDenied(403, "Bearer raw-secret", "/.env?token=xyz", "not-an-ip")

	rep, err := audit.Analyze(audit.AnalyzeOptions{LogPath: logPath, Now: time.Now().UTC()})
	if err != nil {
		t.Fatalf("analyze with auth_denied: %v", err)
	}
	if rep.TotalEvents != 2 {
		t.Fatalf("TotalEvents = %d, want 2 (auth_denied must be isolated)", rep.TotalEvents)
	}
	if len(rep.Versions) != 1 || rep.Versions[0].Calls != 2 || rep.Versions[0].ErrorRate != 0.5 {
		t.Fatalf("server version metrics polluted: %+v", rep.Versions)
	}
	if rep.Observability.AuthDenied != 2 {
		t.Fatalf("Observability.AuthDenied = %d, want 2", rep.Observability.AuthDenied)
	}
	if txt := audit.FormatReportText(rep); !strings.Contains(txt, "[observability]") || !strings.Contains(txt, "auth_denied=2") {
		t.Fatalf("text report missing [observability] auth_denied=2:\n%s", txt)
	}

	data, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read audit log: %v", err)
	}
	content := string(data)
	if strings.Contains(content, "raw-secret") || strings.Contains(content, "token=xyz") || strings.Contains(content, "not-an-ip") {
		t.Fatalf("audit log leaked unsanitized auth_denied fields:\n%s", content)
	}
	if !strings.Contains(content, `"record_kind":"auth_denied"`) || !strings.Contains(content, `"auth_reason":"missing_bearer"`) || !strings.Contains(content, `"auth_reason":"unknown"`) || !strings.Contains(content, `"path_class":"other"`) {
		t.Fatalf("audit log missing expected sanitized auth_denied fields:\n%s", content)
	}
}

func TestFormatReportTextOmitsBareObservabilityHeaderForReadAndNonSpilledRun(t *testing.T) {
	logPath := filepath.Join(t.TempDir(), "audit.jsonl")
	rec := audit.NewRecorder(logPath, "0.5.0+test")
	rec.Append(audit.Event{
		TS:           "2026-12-22T01:00:00Z",
		SID:          "sess2222",
		Seq:          1,
		CVer:         "0.5.0+test",
		SVer:         "0.5.0+test",
		Op:           "read_file",
		HTTPStatus:   200,
		DurMS:        15,
		ReadLines:    20,
		ReadBytes:    512,
		ContinueMode: "none",
	})
	rec.Append(audit.Event{
		TS:         "2026-12-22T01:00:01Z",
		SID:        "sess2222",
		Seq:        2,
		CVer:       "0.5.0+test",
		SVer:       "0.5.0+test",
		Op:         "run-shell",
		HTTPStatus: 200,
		ExitCode:   0,
		DurMS:      40,
		TermReason: "exit",
	})
	rec.Append(audit.Event{
		TS:         "2026-12-22T01:00:02Z",
		SID:        "sess2222",
		Seq:        3,
		CVer:       "0.5.0+test",
		SVer:       "0.5.0+test",
		Op:         "write_file",
		HTTPStatus: 200,
		DurMS:      10,
		FileErr:    "none",
	})

	rep, err := audit.Analyze(audit.AnalyzeOptions{LogPath: logPath, Now: time.Date(2026, 12, 22, 2, 0, 0, 0, time.UTC)})
	if err != nil {
		t.Fatalf("Analyze: %v", err)
	}
	if txt := audit.FormatReportText(rep); strings.Contains(txt, "[observability]") {
		t.Fatalf("expected no bare [observability] header for read_file/non-spilled run/write_file, got:\n%s", txt)
	}
}
