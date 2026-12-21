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

func TestSpillIDFromPath(t *testing.T) {
	cases := []struct {
		in   string
		want string
	}{
		{"/tmp/devd-spill-1000/stdout-1234567890.log", "1234567890"},
		{"stdout-abc_123.log", "abc_123"},
		{"/tmp/devd-spill-1000/other-1234.log", ""},
		{"/tmp/devd-spill-1000/stdout-.log", ""},
		{"/tmp/devd-spill-1000/stdout-1234.txt", ""},
		{"", ""},
	}
	for _, tc := range cases {
		if got := SpillIDFromPath(tc.in); got != tc.want {
			t.Fatalf("SpillIDFromPath(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}
}

func TestCallMetaContextHookAndCaptureWriter(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	rec := NewRecorder(logPath, "0.5.0+test")

	// 1. Patch handler style metadata via context hook.
	hEdit := rec.Middleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		UpdateCallMeta(r.Context(), func(m *CallMeta) {
			m.MatchTier = 2
			m.FileErr = FileErrNone
		})
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	reqEdit := httptest.NewRequest(http.MethodPost, "/v1/edit", nil)
	reqEdit.Header.Set(HeaderMeta, "sid=s1&seq=1&cver=0.5.0&op=edit_file")
	hEdit.ServeHTTP(httptest.NewRecorder(), reqEdit)

	// 2. Invalid enums should be ignored.
	hBad := rec.Middleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		UpdateCallMeta(r.Context(), func(m *CallMeta) {
			m.MatchTier = 9
			m.FileErr = "bogus_err"
			m.ContinueMode = "bogus_mode"
			m.TermReason = "bogus_term"
		})
		w.WriteHeader(http.StatusOK)
	}))
	reqBad := httptest.NewRequest(http.MethodPost, "/v1/edit", nil)
	reqBad.Header.Set(HeaderMeta, "sid=s1&seq=2&cver=0.5.0&op=edit_file")
	hBad.ServeHTTP(httptest.NewRecorder(), reqBad)

	// 3. NDJSON exited frame with spill_id, term_reason, exit_sig.
	hRun := rec.Middleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/x-ndjson")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"event":"exited","exit_code":137,"truncated":true,"spill_bytes":20000,"spill_id":"sp123","term_reason":"signal","exit_sig":9}` + "\n"))
	}))
	reqRun := httptest.NewRequest(http.MethodPost, "/v1/runs", nil)
	reqRun.Header.Set(HeaderMeta, "sid=s1&seq=3&cver=0.5.0&op=run-shell")
	hRun.ServeHTTP(httptest.NewRecorder(), reqRun)

	// 4. Client cancellation without NDJSON exited frame.
	hCancel := rec.Middleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		UpdateCallMeta(r.Context(), func(m *CallMeta) {
			m.TermReason = TermCanceled
			m.SpillID = "sp999"
		})
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"event":"started","pid":123}` + "\n"))
	}))
	reqCancel := httptest.NewRequest(http.MethodPost, "/v1/runs", nil)
	reqCancel.Header.Set(HeaderMeta, "sid=s1&seq=4&cver=0.5.0&op=run-shell")
	hCancel.ServeHTTP(httptest.NewRecorder(), reqCancel)

	raw, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read log: %v", err)
	}
	lines := strings.Split(strings.TrimSpace(string(raw)), "\n")
	if len(lines) != 4 {
		t.Fatalf("expected 4 lines, got %d: %s", len(lines), string(raw))
	}
	var evs [4]Event
	for i := range evs {
		if err := json.Unmarshal([]byte(lines[i]), &evs[i]); err != nil {
			t.Fatalf("unmarshal ev[%d]: %v", i, err)
		}
	}
	if evs[0].MatchTier != 2 || evs[0].FileErr != FileErrNone {
		t.Fatalf("evs[0] unexpected: %+v", evs[0])
	}
	if evs[1].MatchTier != 0 || evs[1].FileErr != "" || evs[1].ContinueMode != "" || evs[1].TermReason != "" {
		t.Fatalf("evs[1] invalid enums leaked: %+v", evs[1])
	}
	if !evs[2].Truncated || evs[2].SpillBytes != 20000 || evs[2].SpillID != "sp123" || evs[2].TermReason != TermSignal || evs[2].ExitSig != 9 {
		t.Fatalf("evs[2] unexpected: %+v", evs[2])
	}
	if evs[3].TermReason != TermCanceled || evs[3].SpillID != "sp999" {
		t.Fatalf("evs[3] unexpected: %+v", evs[3])
	}
}

func TestAnalyzePrimitiveQualityAndUniqueSpillReadback(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	base := time.Date(2026, 12, 22, 4, 0, 0, 0, time.UTC)

	events := []Event{
		// Historical row without new fields.
		{TS: base.Format(time.RFC3339Nano), SID: "s1", Op: "edit_file", HTTPStatus: 200},
		// Two spilled runs (s1 read back 3 times, s2 never read back).
		{TS: base.Add(1 * time.Second).Format(time.RFC3339Nano), SID: "s1", Op: "run-shell", HTTPStatus: 200, Truncated: true, SpillBytes: 25000, SpillID: "id1", TermReason: TermExit},
		{TS: base.Add(2 * time.Second).Format(time.RFC3339Nano), SID: "s1", Op: "run-argv", HTTPStatus: 200, Truncated: true, SpillBytes: 30000, SpillID: "id2", TermReason: TermTimeout},
		{TS: base.Add(3 * time.Second).Format(time.RFC3339Nano), SID: "s1", Op: "run-shell", HTTPStatus: 200, ExitCode: 137, TermReason: TermSignal, ExitSig: 9},
		{TS: base.Add(4 * time.Second).Format(time.RFC3339Nano), SID: "s1", Op: "run-shell", HTTPStatus: 200, TermReason: TermCanceled},
		// Three read_file calls reading back id1.
		{TS: base.Add(5 * time.Second).Format(time.RFC3339Nano), SID: "s1", Op: "read_file", HTTPStatus: 200, ReadLines: 100, ReadBytes: 4000, SliceTruncated: true, ContinueMode: ContinueNextLine, SpillReadback: true, SpillID: "id1"},
		{TS: base.Add(6 * time.Second).Format(time.RFC3339Nano), SID: "s1", Op: "read_file", HTTPStatus: 200, ReadLines: 50, ReadBytes: 46000, SliceTruncated: true, ContinueMode: ContinueNextOffset, SpillReadback: true, SpillID: "id1"},
		{TS: base.Add(7 * time.Second).Format(time.RFC3339Nano), SID: "s1", Op: "read_file", HTTPStatus: 200, ReadLines: 10, ReadBytes: 500, SliceTruncated: false, ContinueMode: ContinueNone, SpillReadback: true, SpillID: "id1"},
		// edit_file quality events.
		{TS: base.Add(8 * time.Second).Format(time.RFC3339Nano), SID: "s1", Op: "edit_file", HTTPStatus: 200, MatchTier: 1, FileErr: FileErrNone},
		{TS: base.Add(9 * time.Second).Format(time.RFC3339Nano), SID: "s1", Op: "edit_file", HTTPStatus: 200, MatchTier: 3, FileErr: FileErrNone},
		{TS: base.Add(10 * time.Second).Format(time.RFC3339Nano), SID: "s1", Op: "edit_file", HTTPStatus: 422, ExitCode: 1, FileErr: FileErrMatch},
		// write_file error event.
		{TS: base.Add(11 * time.Second).Format(time.RFC3339Nano), SID: "s1", Op: "write_file", HTTPStatus: 409, ExitCode: 1, FileErr: FileErrConflict},
	}

	var b strings.Builder
	for _, ev := range events {
		raw, _ := json.Marshal(ev)
		b.Write(raw)
		b.WriteByte('\n')
	}
	if err := os.WriteFile(logPath, []byte(b.String()), 0o600); err != nil {
		t.Fatalf("write log: %v", err)
	}

	rep, err := Analyze(AnalyzeOptions{LogPath: logPath, Now: base.Add(time.Hour)})
	if err != nil {
		t.Fatalf("Analyze: %v", err)
	}

	sr := rep.Observability.SpillReadback
	if sr.UniqueSpilledRuns != 2 || sr.UniqueSpilledReadBack != 1 || sr.SpillReadbackCalls != 3 || sr.Rate != 0.5 {
		t.Fatalf("unexpected spill_readback: %+v", sr)
	}

	eq := rep.Observability.EditQuality
	if eq.N != 3 || eq.TierCounts["1"] != 1 || eq.TierCounts["3"] != 1 || eq.FileErrCounts[FileErrNone] != 2 || eq.FileErrCounts[FileErrMatch] != 1 {
		t.Fatalf("unexpected edit_quality: %+v", eq)
	}
	if eq.WriteFileErrCounts[FileErrConflict] != 1 {
		t.Fatalf("unexpected write_file_err_counts: %+v", eq.WriteFileErrCounts)
	}

	rp := rep.Observability.ReadPagination
	if rp.N != 3 || rp.SliceTruncated != 2 || rp.TotalReadLines != 160 || rp.TotalReadBytes != 50500 {
		t.Fatalf("unexpected read_pagination: %+v", rp)
	}
	if rp.ContinueModes[ContinueNextLine] != 1 || rp.ContinueModes[ContinueNextOffset] != 1 || rp.ContinueModes[ContinueNone] != 1 {
		t.Fatalf("unexpected continue_modes: %+v", rp.ContinueModes)
	}

	rt := rep.Observability.RunTermination
	if rt.N != 4 || rt.TermReasons[TermExit] != 1 || rt.TermReasons[TermTimeout] != 1 || rt.TermReasons[TermSignal] != 1 || rt.TermReasons[TermCanceled] != 1 {
		t.Fatalf("unexpected run_termination: %+v", rt)
	}
	if rt.ExitSigs["9"] != 1 {
		t.Fatalf("unexpected exit_sigs: %+v", rt.ExitSigs)
	}

	text := FormatReportText(rep)
	for _, want := range []string{"[observability]", "spill_readback=50%", "n=2", "edit_quality=", "n=3", "t1:1", "t3:1"} {
		if !strings.Contains(text, want) {
			t.Fatalf("FormatReportText missing %q:\n%s", want, text)
		}
	}
}
