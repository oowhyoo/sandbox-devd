package audit

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestEventSchemaOmitEmptyAndHistoricalCompat(t *testing.T) {
	ev := Event{
		TS:         "2026-12-22T00:00:00Z",
		SID:        "s1",
		Seq:        1,
		CVer:       "0.5.0",
		SVer:       "0.5.0",
		Op:         "status",
		HTTPStatus: 200,
	}
	raw, err := json.Marshal(ev)
	if err != nil {
		t.Fatalf("marshal minimal event: %v", err)
	}
	s := string(raw)
	for _, absent := range []string{
		"req_id", "record_kind", "client_sent_ms", "batch_id",
		"client_dur_ms", "dial_ms", "err_cat", "auth_reason",
		"pool_reused", "auto_tilde", "cap_mode", "input_mode",
		"match_tier", "file_err", "read_lines", "read_bytes",
		"slice_truncated", "continue_mode", "spill_readback",
		"spill_id", "term_reason", "exit_sig",
	} {
		if strings.Contains(s, `"`+absent+`"`) {
			t.Fatalf("expected optional field %q to be omitted, got %s", absent, s)
		}
	}

	// Historical log line lacking all new fields parses cleanly.
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	legacy := `{"ts":"2026-12-01T00:00:00Z","sid":"old1","seq":1,"cver":"0.3.0","sver":"0.3.0","op":"run-shell","http_status":200,"exit_code":0,"dur_ms":42}` + "\n"
	if err := os.WriteFile(logPath, []byte(legacy), 0o600); err != nil {
		t.Fatalf("write legacy log: %v", err)
	}
	rep, err := Analyze(AnalyzeOptions{LogPath: logPath})
	if err != nil {
		t.Fatalf("Analyze legacy log: %v", err)
	}
	if rep.TotalEvents != 1 || rep.SkippedLines != 0 {
		t.Fatalf("unexpected legacy report: total=%d skipped=%d", rep.TotalEvents, rep.SkippedLines)
	}
}

func TestRecorderPersistsReqIDClientSentAndBatchID(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	rec := NewRecorder(logPath, "0.5.0+test")

	h := rec.Middleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))

	req := httptest.NewRequest(http.MethodGet, "/v1/health", nil)
	req.Header.Set(HeaderMeta, "sid=s1&seq=1&cver=0.5.0&op=status&client_sent_ms=1766346000123&batch_id=batch-42")
	req.Header.Set(HeaderReqID, "a1b2c3d4e5f60708")
	h.ServeHTTP(httptest.NewRecorder(), req)

	// Invalid req_id containing whitespace/control chars should be sanitized or dropped.
	reqBad := httptest.NewRequest(http.MethodGet, "/v1/health", nil)
	reqBad.Header.Set(HeaderMeta, "sid=s1&seq=2&cver=0.5.0&op=status")
	reqBad.Header.Set(HeaderReqID, "bad id\r\nheader")
	h.ServeHTTP(httptest.NewRecorder(), reqBad)

	raw, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read log: %v", err)
	}
	lines := strings.Split(strings.TrimSpace(string(raw)), "\n")
	if len(lines) != 2 {
		t.Fatalf("expected 2 lines, got %d: %s", len(lines), string(raw))
	}

	var ev1, ev2 Event
	if err := json.Unmarshal([]byte(lines[0]), &ev1); err != nil {
		t.Fatalf("unmarshal ev1: %v", err)
	}
	if ev1.ReqID != "a1b2c3d4e5f60708" {
		t.Fatalf("ev1.ReqID = %q, want a1b2c3d4e5f60708", ev1.ReqID)
	}
	if ev1.ClientSentMS != 1766346000123 {
		t.Fatalf("ev1.ClientSentMS = %d, want 1766346000123", ev1.ClientSentMS)
	}
	if ev1.BatchID != "batch-42" {
		t.Fatalf("ev1.BatchID = %q, want batch-42", ev1.BatchID)
	}

	if err := json.Unmarshal([]byte(lines[1]), &ev2); err != nil {
		t.Fatalf("unmarshal ev2: %v", err)
	}
	if strings.ContainsAny(ev2.ReqID, " \r\n") {
		t.Fatalf("ev2.ReqID was not sanitized: %q", ev2.ReqID)
	}
}

func TestAnalyzeAndComputeVersionsIsolateNonServerRecords(t *testing.T) {
	dir := t.TempDir()
	base := time.Date(2026, 12, 22, 4, 0, 0, 0, time.UTC)

	serverOnly := []Event{
		{TS: base.Format(time.RFC3339Nano), SID: "s1", Seq: 1, CVer: "0.5.0", SVer: "0.5.0", Op: "run-shell", HTTPStatus: 200, ExitCode: 0, DurMS: 100},
		{TS: base.Add(time.Second).Format(time.RFC3339Nano), SID: "s1", Seq: 2, CVer: "0.5.0", SVer: "0.5.0", Op: "run-shell", HTTPStatus: 200, ExitCode: 1, DurMS: 200},
	}
	mixed := append(append([]Event(nil), serverOnly...),
		Event{TS: base.Add(2 * time.Second).Format(time.RFC3339Nano), SID: "s1", CVer: "0.5.0", SVer: "0.5.0", RecordKind: RecordKindClientTiming, Op: "run-shell", ClientDurMS: 9999, DurMS: 9999, HTTPStatus: 500, ExitCode: 1},
		Event{TS: base.Add(3 * time.Second).Format(time.RFC3339Nano), SID: "s1", CVer: "0.5.0", SVer: "0.5.0", RecordKind: RecordKindClientFailure, Op: "patch", ErrCat: "retired_cmd", HTTPStatus: 0, ExitCode: 2, DurMS: 8888},
		Event{TS: base.Add(4 * time.Second).Format(time.RFC3339Nano), SID: "unknown", CVer: "unknown", SVer: "0.5.0", RecordKind: RecordKindAuthDenied, AuthReason: "bad_token", HTTPStatus: 401, ExitCode: 1, DurMS: 7777},
	)

	writeLog := func(name string, evs []Event) string {
		p := filepath.Join(dir, name)
		var b strings.Builder
		for _, ev := range evs {
			raw, _ := json.Marshal(ev)
			b.Write(raw)
			b.WriteByte('\n')
		}
		if err := os.WriteFile(p, []byte(b.String()), 0o600); err != nil {
			t.Fatalf("write %s: %v", name, err)
		}
		return p
	}

	repServer, err := Analyze(AnalyzeOptions{LogPath: writeLog("server.jsonl", serverOnly), Now: base.Add(time.Hour)})
	if err != nil {
		t.Fatalf("Analyze server-only: %v", err)
	}
	repMixed, err := Analyze(AnalyzeOptions{LogPath: writeLog("mixed.jsonl", mixed), Now: base.Add(time.Hour)})
	if err != nil {
		t.Fatalf("Analyze mixed: %v", err)
	}

	if repMixed.TotalEvents != repServer.TotalEvents {
		t.Fatalf("TotalEvents mismatch: mixed=%d server=%d", repMixed.TotalEvents, repServer.TotalEvents)
	}
	if len(repMixed.Versions) != len(repServer.Versions) {
		t.Fatalf("Versions len mismatch: mixed=%d server=%d", len(repMixed.Versions), len(repServer.Versions))
	}
	mv, sv := repMixed.Versions[0], repServer.Versions[0]
	if mv.Calls != sv.Calls || mv.Errors != sv.Errors || mv.ErrorRate != sv.ErrorRate || mv.P50MS != sv.P50MS || mv.P95MS != sv.P95MS {
		t.Fatalf("version metrics polluted by non-server records:\nmixed:  %+v\nserver: %+v", mv, sv)
	}

	// Direct computeVersions check.
	var parsed []parsedEvent
	for _, ev := range mixed {
		ts, _ := time.Parse(time.RFC3339Nano, ev.TS)
		parsed = append(parsed, parsedEvent{Event: ev, at: ts})
	}
	direct := computeVersions(parsed, nil)
	if len(direct) != 1 || direct[0].Calls != 2 || direct[0].Errors != 1 {
		t.Fatalf("computeVersions did not filter non-server records: %+v", direct)
	}
}

func TestFrictionRetryUsesClientSentMSAndBatchID(t *testing.T) {
	base := time.Date(2026, 12, 22, 4, 0, 0, 0, time.UTC)
	prevMS := base.UnixMilli()

	// Case 1: Same batch_id -> parallel calls, NOT a retry even if server timestamps are 2s apart.
	evsBatch := []parsedEvent{
		{
			Event: Event{SID: "s1", CWD: "app", Op: "run-argv", CmdHead: "go test ./...", HTTPStatus: 200, ExitCode: 1, DurMS: 100, BatchID: "b1"},
			at:    base,
		},
		{
			Event: Event{SID: "s1", CWD: "app", Op: "run-argv", CmdHead: "go test ./...", HTTPStatus: 200, ExitCode: 0, DurMS: 100, BatchID: "b1"},
			at:    base.Add(2 * time.Second),
		},
	}
	if rep := computeRetries(map[string][]parsedEvent{"s1": evsBatch}); rep.Count != 0 {
		t.Fatalf("expected 0 retries for same batch_id, got %d (%+v)", rep.Count, rep.Clusters)
	}

	// Case 2: client_sent_ms of cur is BEFORE prev finished -> parallel call, NOT a retry.
	evsSent := []parsedEvent{
		{
			Event: Event{SID: "s1", CWD: "app", Op: "run-argv", CmdHead: "go test ./...", HTTPStatus: 200, ExitCode: 1, DurMS: 2000, ClientSentMS: prevMS},
			at:    base,
		},
		{
			Event: Event{SID: "s1", CWD: "app", Op: "run-argv", CmdHead: "go test ./...", HTTPStatus: 200, ExitCode: 0, DurMS: 100, ClientSentMS: prevMS + 100},
			at:    base.Add(3 * time.Second),
		},
	}
	if rep := computeRetries(map[string][]parsedEvent{"s1": evsSent}); rep.Count != 0 {
		t.Fatalf("expected 0 retries when client_sent_ms < prevDone, got %d (%+v)", rep.Count, rep.Clusters)
	}

	// Case 3: Sequential retry with client_sent_ms well after prev finished -> counts as 1 retry.
	evsRetry := []parsedEvent{
		{
			Event: Event{SID: "s1", CWD: "app", Op: "run-argv", CmdHead: "go test ./...", HTTPStatus: 200, ExitCode: 1, DurMS: 500, ClientSentMS: prevMS},
			at:    base,
		},
		{
			Event: Event{SID: "s1", CWD: "app", Op: "run-argv", CmdHead: "go test ./...", HTTPStatus: 200, ExitCode: 0, DurMS: 400, ClientSentMS: prevMS + 5000},
			at:    base.Add(5 * time.Second),
		},
	}
	if rep := computeRetries(map[string][]parsedEvent{"s1": evsRetry}); rep.Count != 1 {
		t.Fatalf("expected 1 retry for sequential client_sent_ms, got %d (%+v)", rep.Count, rep.Clusters)
	}
}
