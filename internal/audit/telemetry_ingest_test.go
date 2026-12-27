package audit

import (
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func encodeTestTelemetry(t *testing.T, v any) string {
	t.Helper()
	raw, err := json.Marshal(v)
	if err != nil {
		t.Fatalf("marshal telemetry: %v", err)
	}
	return base64.RawURLEncoding.EncodeToString(raw)
}

func TestRecorderIngestsValidTelemetryAndDedupsRetries(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	rec := NewRecorder(logPath, "0.5.0+test")

	h := rec.Middleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))

	nowMS := time.Now().UnixMilli()
	hdr := encodeTestTelemetry(t, map[string]any{
		"v": 1,
		"items": []map[string]any{
			{
				"id":            "t-dup-1",
				"k":             "timing",
				"op":            "run-shell",
				"req_id":        "a1b2c3d4e5f60708",
				"client_dur_ms": 412,
				"dial_ms":       38,
				"pool_reused":   true,
				"auto_tilde":    true,
				"cap_mode":      "default",
				"input_mode":    "inline",
				"at_ms":         nowMS - 1000,
			},
			{
				"id":            "f-1",
				"k":             "failure",
				"op":            "patch",
				"err_cat":       "retired_cmd",
				"client_dur_ms": 4,
				"at_ms":         nowMS - 500,
			},
		},
	})

	// Simulate two pool retry attempts carrying the exact same telemetry header.
	for i := 0; i < 2; i++ {
		req := httptest.NewRequest(http.MethodGet, "/v1/health", nil)
		req.Header.Set(HeaderMeta, "sid=s1&seq=1&cver=0.5.0&op=status")
		req.Header.Set(HeaderTelemetry, hdr)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("attempt %d status = %d, want 200", i, w.Code)
		}
	}

	raw, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read log: %v", err)
	}
	lines := strings.Split(strings.TrimSpace(string(raw)), "\n")
	var timings, failures, servers []Event
	for _, line := range lines {
		var ev Event
		if err := json.Unmarshal([]byte(line), &ev); err != nil {
			t.Fatalf("unmarshal line %q: %v", line, err)
		}
		switch ev.RecordKind {
		case RecordKindClientTiming:
			timings = append(timings, ev)
		case RecordKindClientFailure:
			failures = append(failures, ev)
		case "":
			servers = append(servers, ev)
		}
	}
	if len(servers) != 2 {
		t.Fatalf("expected 2 server events, got %d", len(servers))
	}
	if len(timings) != 1 {
		t.Fatalf("expected 1 deduplicated client_timing event, got %d", len(timings))
	}
	if timings[0].ClientDurMS != 412 || timings[0].DialMS != 38 || !timings[0].PoolReused || !timings[0].AutoTilde {
		t.Fatalf("unexpected timing event: %+v", timings[0])
	}
	if timings[0].CapMode != "default" || timings[0].InputMode != "inline" || timings[0].ReqID != "a1b2c3d4e5f60708" {
		t.Fatalf("unexpected timing metadata: %+v", timings[0])
	}
	if len(failures) != 1 || failures[0].ErrCat != "retired_cmd" {
		t.Fatalf("unexpected failure events: %+v", failures)
	}
}

func TestRecorderSilentlyIgnoresMalformedOversizedAndInvalidTelemetry(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	rec := NewRecorder(logPath, "0.5.0+test")

	h := rec.Middleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))

	nowMS := time.Now().UnixMilli()
	tooOld := nowMS - int64(72*time.Hour/time.Millisecond)

	cases := []struct {
		name string
		hdr  string
	}{
		{"invalid_base64", "!!!not-base64!!!"},
		{"invalid_json", base64.RawURLEncoding.EncodeToString([]byte("{bad"))},
		{"wrong_version", encodeTestTelemetry(t, map[string]any{"v": 99, "items": []any{}})},
		{"oversized_header", strings.Repeat("A", 8*1024+1)},
		{"invalid_enums_and_bounds", encodeTestTelemetry(t, map[string]any{
			"v": 1,
			"items": []map[string]any{
				{"id": "bad1", "k": "bogus", "op": "status", "client_dur_ms": 10, "at_ms": nowMS},
				{"id": "bad2", "k": "timing", "op": "status", "client_dur_ms": -5, "at_ms": nowMS},
				{"id": "bad3", "k": "timing", "op": "status", "client_dur_ms": 10, "dial_ms": -1, "at_ms": nowMS},
				{"id": "bad4", "k": "timing", "op": "status", "client_dur_ms": 10, "cap_mode": "evil", "at_ms": nowMS},
				{"id": "bad5", "k": "timing", "op": "status", "client_dur_ms": 10, "input_mode": "evil", "at_ms": nowMS},
				{"id": "bad6", "k": "failure", "op": "patch", "err_cat": "evil", "client_dur_ms": 10, "at_ms": nowMS},
				{"id": "bad7", "k": "timing", "op": "status", "client_dur_ms": 10, "at_ms": tooOld},
				{"id": "bad8", "k": "timing", "op": "evil_free_text", "client_dur_ms": 10, "at_ms": nowMS},
			},
		})},
	}

	for _, tc := range cases {
		req := httptest.NewRequest(http.MethodGet, "/v1/health", nil)
		req.Header.Set(HeaderMeta, "sid=s1&seq=1&cver=0.5.0&op=status")
		req.Header.Set(HeaderTelemetry, tc.hdr)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("%s: primary request failed with %d", tc.name, w.Code)
		}
	}

	raw, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read log: %v", err)
	}
	for _, line := range strings.Split(strings.TrimSpace(string(raw)), "\n") {
		var ev Event
		if err := json.Unmarshal([]byte(line), &ev); err != nil {
			t.Fatalf("unmarshal: %v", err)
		}
		if ev.RecordKind != "" {
			t.Fatalf("expected invalid telemetry to be ignored, got %+v", ev)
		}
	}
}

func TestRecorderSkipsTelemetryLineExceedingMaxBytes(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	t.Setenv("DEVD_AUDIT_MAX_BYTES", "120")
	rec := NewRecorder(logPath, "0.5.0+test")

	h := rec.Middleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))

	nowMS := time.Now().UnixMilli()
	hdr := encodeTestTelemetry(t, map[string]any{
		"v": 1,
		"items": []map[string]any{
			{"id": "big1", "k": "timing", "op": "run-shell", "req_id": "a1b2c3d4e5f60708", "client_dur_ms": 100, "dial_ms": 10, "at_ms": nowMS},
		},
	})
	req := httptest.NewRequest(http.MethodGet, "/v1/health", nil)
	req.Header.Set(HeaderMeta, "sid=s1&seq=1&cver=0.5.0&op=status")
	req.Header.Set(HeaderTelemetry, hdr)
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", w.Code)
	}

	raw, _ := os.ReadFile(logPath)
	for _, line := range strings.Split(strings.TrimSpace(string(raw)), "\n") {
		if line == "" {
			continue
		}
		var ev Event
		if err := json.Unmarshal([]byte(line), &ev); err == nil && ev.RecordKind == RecordKindClientTiming {
			t.Fatalf("expected oversized telemetry line (> DEVD_AUDIT_MAX_BYTES) to be dropped, got %s", line)
		}
	}
}

func TestAnalyzeComputesE2ELatencyAndFormatsObservabilitySection(t *testing.T) {
	dir := t.TempDir()
	base := time.Date(2026, 12, 22, 4, 0, 0, 0, time.UTC)
	evs := []Event{
		{TS: base.Format(time.RFC3339Nano), SID: "s1", Seq: 1, CVer: "0.5.0", SVer: "0.5.0", Op: "run-shell", HTTPStatus: 200, ExitCode: 0, DurMS: 50},
		{TS: base.Add(time.Second).Format(time.RFC3339Nano), SID: "s1", Seq: 2, CVer: "0.5.0", SVer: "0.5.0", Op: "run-shell", HTTPStatus: 200, ExitCode: 0, DurMS: 100},
		{TS: base.Add(2 * time.Second).Format(time.RFC3339Nano), SID: "s1", CVer: "0.5.0", SVer: "0.5.0", RecordKind: RecordKindClientTiming, Op: "run-shell", ClientDurMS: 120, DialMS: 0},
		{TS: base.Add(3 * time.Second).Format(time.RFC3339Nano), SID: "s1", CVer: "0.5.0", SVer: "0.5.0", RecordKind: RecordKindClientTiming, Op: "run-shell", ClientDurMS: 300, DialMS: 45},
	}
	var b strings.Builder
	for _, ev := range evs {
		raw, _ := json.Marshal(ev)
		b.Write(raw)
		b.WriteByte('\n')
	}
	logPath := filepath.Join(dir, "audit.jsonl")
	if err := os.WriteFile(logPath, []byte(b.String()), 0o600); err != nil {
		t.Fatalf("write log: %v", err)
	}

	rep, err := Analyze(AnalyzeOptions{LogPath: logPath, Now: base.Add(time.Hour)})
	if err != nil {
		t.Fatalf("Analyze: %v", err)
	}
	e2e := rep.Observability.E2ELatency
	if e2e.Samples != 2 || e2e.ServerSamples != 2 {
		t.Fatalf("unexpected sample counts: %+v", e2e)
	}
	if e2e.ClientP50MS != 120 || e2e.ClientP95MS != 300 {
		t.Fatalf("unexpected client percentiles: %+v", e2e)
	}
	if e2e.ServerP50MS != 50 || e2e.ServerP95MS != 100 {
		t.Fatalf("unexpected server percentiles: %+v", e2e)
	}
	if e2e.DialP50MS != 0 || e2e.DialP95MS != 45 {
		t.Fatalf("unexpected dial percentiles: %+v", e2e)
	}

	text := FormatReportText(rep)
	if !strings.Contains(text, "[observability]") || !strings.Contains(text, "e2e_latency") || !strings.Contains(text, "n=2") {
		t.Fatalf("expected [observability] e2e_latency in text output, got:\n%s", text)
	}
}

func TestComputeE2ELatencyPairsServerDurationsByReqID(t *testing.T) {
	dir := t.TempDir()
	base := time.Date(2026, 12, 22, 4, 0, 0, 0, time.UTC)
	evs := []Event{
		// Unrelated historical server event with huge latency that must be excluded when req_id matches exist.
		{TS: base.Format(time.RFC3339Nano), SID: "s0", Seq: 1, CVer: "0.4.0", SVer: "0.4.0", Op: "run-shell", ReqID: "old-unmatched", HTTPStatus: 200, DurMS: 9999},
		{TS: base.Add(time.Second).Format(time.RFC3339Nano), SID: "s1", Seq: 1, CVer: "0.5.0", SVer: "0.5.0", Op: "run-shell", ReqID: "req-a", HTTPStatus: 200, DurMS: 30},
		{TS: base.Add(2 * time.Second).Format(time.RFC3339Nano), SID: "s1", Seq: 2, CVer: "0.5.0", SVer: "0.5.0", Op: "run-shell", ReqID: "req-b", HTTPStatus: 200, DurMS: 70},
		{TS: base.Add(3 * time.Second).Format(time.RFC3339Nano), SID: "s1", CVer: "0.5.0", SVer: "0.5.0", RecordKind: RecordKindClientTiming, Op: "run-shell", ReqID: "req-a", ClientDurMS: 90, DialMS: 0},
		{TS: base.Add(4 * time.Second).Format(time.RFC3339Nano), SID: "s1", CVer: "0.5.0", SVer: "0.5.0", RecordKind: RecordKindClientTiming, Op: "run-shell", ReqID: "req-b", ClientDurMS: 180, DialMS: 20},
	}
	var b strings.Builder
	for _, ev := range evs {
		raw, _ := json.Marshal(ev)
		b.Write(raw)
		b.WriteByte('\n')
	}
	logPath := filepath.Join(dir, "audit.jsonl")
	if err := os.WriteFile(logPath, []byte(b.String()), 0o600); err != nil {
		t.Fatalf("write log: %v", err)
	}
	rep, err := Analyze(AnalyzeOptions{LogPath: logPath, Now: base.Add(time.Hour)})
	if err != nil {
		t.Fatalf("Analyze: %v", err)
	}
	e2e := rep.Observability.E2ELatency
	if e2e.Samples != 2 || e2e.ServerSamples != 2 {
		t.Fatalf("expected 2 paired server samples, got %+v", e2e)
	}
	if e2e.ServerP50MS != 30 || e2e.ServerP95MS != 70 {
		t.Fatalf("expected paired server p50=30 p95=70 (excluding 9999), got %+v", e2e)
	}
}

func TestValidateTelemetryOpsExcludesJobAndAcceptsRun(t *testing.T) {
	now := time.Now()
	for _, op := range []string{"job-start", "job-list", "job-logs", "job-wait", "job-cancel", "jobs", "logs", "cancel"} {
		_, _, ok := validateTelemetryItem(telemetryItem{ID: "j1", K: "timing", Op: op, ClientDurMS: 10, AtMS: now.UnixMilli()}, now)
		if ok {
			t.Fatalf("expected excluded op %q to be rejected", op)
		}
	}
	_, kind, ok := validateTelemetryItem(telemetryItem{ID: "r1", K: "timing", Op: "run", ClientDurMS: 10, AtMS: now.UnixMilli()}, now)
	if !ok || kind != RecordKindClientTiming {
		t.Fatalf("expected op \"run\" to be accepted as %q, got ok=%v kind=%q", RecordKindClientTiming, ok, kind)
	}
}

func TestPiggybackedTelemetryPreservesOriginSIDAcrossConcurrentSessions(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	rec := NewRecorder(logPath, "0.5.0+test")
	h := rec.Middleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))

	// 1. Session A (sid=sess_a) executes req_id=req_a1.
	reqA := httptest.NewRequest(http.MethodPost, "/v1/runs", nil)
	reqA.Header.Set(HeaderMeta, "sid=sess_a&seq=1&cver=0.5.0%2Ba&tag=worker-a&op=run-argv")
	reqA.Header.Set(HeaderReqID, "req_a1")
	wA := httptest.NewRecorder()
	h.ServeHTTP(wA, reqA)

	// 2. Session B (sid=sess_b) flushes shared telemetry buffer containing:
	//    - legacy un-stamped timing item for req_a1 (resolved via server reqIdentity cache)
	//    - client-stamped failure item from sess_c (no prior server record, resolved via item.SID)
	nowMS := time.Now().UnixMilli()
	hdr := encodeTestTelemetry(t, map[string]any{
		"v": 1,
		"items": []map[string]any{
			{"id": "t_a1", "k": "timing", "op": "run-argv", "req_id": "req_a1", "client_dur_ms": 42, "at_ms": nowMS},
			{"id": "f_c1", "k": "failure", "sid": "sess_c", "cver": "0.5.0+c", "tag": "worker-c", "op": "read_file", "req_id": "req_c_fail", "err_cat": "timeout", "client_dur_ms": 500, "at_ms": nowMS},
		},
	})
	reqB := httptest.NewRequest(http.MethodPost, "/v1/runs", nil)
	reqB.Header.Set(HeaderMeta, "sid=sess_b&seq=1&cver=0.5.0+b&tag=worker-b&op=run-argv")
	reqB.Header.Set(HeaderReqID, "req_b1")
	reqB.Header.Set(HeaderTelemetry, hdr)
	wB := httptest.NewRecorder()
	h.ServeHTTP(wB, reqB)

	raw, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read audit log: %v", err)
	}
	var srvA, cliA, failC Event
	for _, line := range strings.Split(strings.TrimSpace(string(raw)), "\n") {
		var ev Event
		if err := json.Unmarshal([]byte(line), &ev); err != nil {
			t.Fatalf("unmarshal %s: %v", line, err)
		}
		switch {
		case ev.RecordKind == "" && ev.ReqID == "req_a1":
			srvA = ev
		case ev.RecordKind == RecordKindClientTiming && ev.ReqID == "req_a1":
			cliA = ev
		case ev.RecordKind == RecordKindClientFailure && ev.ReqID == "req_c_fail":
			failC = ev
		}
	}
	if srvA.SID != "sess_a" || cliA.SID != "sess_a" || cliA.Tag != "worker-a" || cliA.CVer != "0.5.0+a" {
		t.Fatalf("expected req_a1 client_timing to match server sid=sess_a/tag=worker-a, got srv=%+v cli=%+v", srvA, cliA)
	}
	if failC.SID != "sess_c" || failC.Tag != "worker-c" || failC.CVer != "0.5.0+c" {
		t.Fatalf("expected client_failure to preserve item sid=sess_c/tag=worker-c, got %+v", failC)
	}
}
