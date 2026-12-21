package audit

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestRecorderRotationAndConcurrency(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	t.Setenv("DEVD_AUDIT_MAX_BYTES", "512")

	rec := NewRecorder(logPath, "0.3.0+test")
	var wg sync.WaitGroup
	for g := 0; g < 4; g++ {
		wg.Add(1)
		go func(worker int) {
			defer wg.Done()
			for i := 0; i < 15; i++ {
				rec.Append(Event{
					TS:      "2026-12-12T00:00:00Z",
					SID:     fmt.Sprintf("deadbeef0000%02d%02d", worker, i),
					Seq:     i + 1,
					CVer:    "0.3.0+test",
					SVer:    "0.3.0+test",
					Op:      "run-shell",
					CmdHead: strings.Repeat("x", 100),
				})
			}
		}(g)
	}
	wg.Wait()

	for _, name := range []string{logPath, logPath + ".1", logPath + ".2", logPath + ".3", logPath + ".4"} {
		info, err := os.Stat(name)
		if err != nil {
			t.Fatalf("expected rotated file %s to exist: %v", name, err)
		}
		if runtime.GOOS != "windows" && info.Mode().Perm() != 0o600 {
			t.Fatalf("expected 0600 mode on %s, got %o", name, info.Mode().Perm())
		}
	}
	if _, err := os.Stat(logPath + ".5"); !os.IsNotExist(err) {
		t.Fatalf("expected at most .4 backup files, but .5 exists")
	}
}

func TestRedactTextAndLegacyMeta(t *testing.T) {
	in := strings.Join([]string{
		"curl -H 'Authorization: " + "Bea" + "rer topsecret'",
		"dvk1_" + "1234abcd",
		"dvt1." + "abc.def",
		"TOK" + "EN=myval",
		"PASS" + "WORD='pw'",
	}, " ")
	out := RedactText(in)
	for _, bad := range []string{"topsecret", "1234abcd", "abc.def", "myval", "pw"} {
		if strings.Contains(out, bad) {
			t.Fatalf("redaction failed for %q in %q", bad, out)
		}
	}

	extra := `PI_KEY_9527="sk-8QeO2dx1q53PXxnNavYV3U2" --api-key supersecret ghp_1234567890abcdef1234 monkey=1 https://example.com`
	redExtra := RedactText(extra)
	for _, bad := range []string{"sk-8QeO2dx1q53PXxnNavYV3U2", "supersecret", "ghp_1234567890abcdef1234"} {
		if strings.Contains(redExtra, bad) {
			t.Fatalf("structural redaction failed for %q in %q", bad, redExtra)
		}
	}
	for _, keep := range []string{"monkey=1", "https://example.com"} {
		if !strings.Contains(redExtra, keep) {
			t.Fatalf("structural redaction over-redacted %q in %q", keep, redExtra)
		}
	}

	req := httptest.NewRequest(http.MethodGet, "/v1/health", nil)
	meta := parseMeta("", req)
	if meta.SID != "unknown" || meta.CVer != "legacy" || !shouldSkipAudit(req, meta) {
		t.Fatalf("unexpected legacy health meta: %+v", meta)
	}
	statusMeta := parseMeta("sid=abc12345&op=status", req)
	if shouldSkipAudit(req, statusMeta) {
		t.Fatalf("explicit status should not be skipped")
	}
}

func TestExtractContextDocsNestedNodes(t *testing.T) {
	cmd := "cat ~/AGENTS.md ~/projects/server-config/docs/nodes/win/README.md ~/projects/server-config/docs/nodes/openwrt/openclash-tuning.md docs/nodes/android.md"
	got := extractContextDocs(cmd)
	want := []string{
		"AGENTS.md",
		"docs/nodes/win/README.md",
		"docs/nodes/openwrt/openclash-tuning.md",
		"docs/nodes/android.md",
	}
	if len(got) != len(want) {
		t.Fatalf("extractContextDocs got %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("extractContextDocs[%d] = %q, want %q", i, got[i], want[i])
		}
	}
	if !hasNodesDocUpTo([]parsedEvent{{Event: Event{ContextDocs: got}}}, 0) {
		t.Fatalf("expected nested docs/nodes/<node>/README.md to satisfy progressive compliance")
	}
}

func TestShouldSkipPostAuditAndExtractTools(t *testing.T) {
	reqZero := httptest.NewRequest(http.MethodGet, "/v1/jobs/j1/logs?stdout_offset=0&stderr_offset=0", nil)
	reqOff := httptest.NewRequest(http.MethodGet, "/v1/jobs/j1/logs?stdout_offset=128&stderr_offset=0", nil)

	if !shouldSkipPostAudit(reqZero, Event{Op: "job-logs-poll", HTTPStatus: 200}) {
		t.Fatalf("expected 200 job-logs-poll to be skipped")
	}
	if shouldSkipPostAudit(reqZero, Event{Op: "job-logs-poll", HTTPStatus: 404}) {
		t.Fatalf("expected 404 job-logs-poll to be kept")
	}
	if shouldSkipPostAudit(reqZero, Event{Op: "job-logs", HTTPStatus: 200}) {
		t.Fatalf("expected initial job-logs at offset 0 to be kept")
	}
	if !shouldSkipPostAudit(reqOff, Event{Op: "job-logs", HTTPStatus: 200}) {
		t.Fatalf("expected legacy non-zero-offset job-logs poll to be skipped")
	}

	script := "set -euo pipefail\nfor f in a b; do\npython3 - << 'PY'\nimport json\nprint(json.dumps({}))\nPY\ndone\ngit status\n"
	tools := extractTools(nil, script)
	for _, bad := range []string{"set", "for", "import", "done"} {
		for _, got := range tools {
			if got == bad {
				t.Fatalf("extractTools should not include %q, got %v", bad, tools)
			}
		}
	}
	if len(tools) != 2 || tools[0] != "python3" || tools[1] != "git" {
		t.Fatalf("extractTools got %v, want [python3 git]", tools)
	}
}

func TestAnalyzeIncludesRotatedAuditLogs(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	now := time.Date(2026, 12, 16, 12, 0, 0, 0, time.UTC)

	writeEvents := func(path string, evs []Event) {
		t.Helper()
		var buf strings.Builder
		for _, ev := range evs {
			raw, err := json.Marshal(ev)
			if err != nil {
				t.Fatalf("marshal: %v", err)
			}
			buf.Write(raw)
			buf.WriteByte('\n')
		}
		if err := os.WriteFile(path, []byte(buf.String()), 0o600); err != nil {
			t.Fatalf("write %s: %v", path, err)
		}
	}

	writeEvents(logPath+".2", []Event{
		{TS: now.Add(-30 * time.Hour).Format(time.RFC3339Nano), SID: "s1", Seq: 1, CVer: "0.4.3", SVer: "0.4.3", Op: "status", HTTPStatus: 200},
		{TS: now.Add(-10 * time.Hour).Format(time.RFC3339Nano), SID: "s1", Seq: 2, CVer: "0.4.3", SVer: "0.4.3", Op: "run-shell", HTTPStatus: 200},
	})
	writeEvents(logPath+".1", []Event{
		{TS: now.Add(-5 * time.Hour).Format(time.RFC3339Nano), SID: "s1", Seq: 3, CVer: "0.4.3", SVer: "0.4.3", Op: "job-wait", HTTPStatus: 200},
	})
	writeEvents(logPath, []Event{
		{TS: now.Add(-1 * time.Hour).Format(time.RFC3339Nano), SID: "s1", Seq: 4, CVer: "0.4.3", SVer: "0.4.3", Op: "status", HTTPStatus: 200},
	})

	rep, err := Analyze(AnalyzeOptions{LogPath: logPath, Since: 24 * time.Hour, Now: now})
	if err != nil {
		t.Fatalf("Analyze: %v", err)
	}
	if rep.TotalEvents != 3 {
		t.Fatalf("TotalEvents = %d, want 3 (should include rotated .1 and .2)", rep.TotalEvents)
	}
	if rep.Redundancy.OpCounts["job-wait"] != 1 {
		t.Fatalf("job-wait count = %d, want 1", rep.Redundancy.OpCounts["job-wait"])
	}
}

func TestRedactTextBooleanFlagsNotOverRedacted(t *testing.T) {
	ghCmd := "gh repo create my-repo --private --source=. --remote=origin --push"
	if got := RedactText(ghCmd); got != ghCmd {
		t.Fatalf("over-redacted gh command:\n got: %q\nwant: %q", got, ghCmd)
	}

	privatePos := "gh repo create my-repo --private my-desc"
	if got := RedactText(privatePos); got != privatePos {
		t.Fatalf("over-redacted positional arg after --private:\n got: %q\nwant: %q", got, privatePos)
	}

	nextFlag := "tool --token --verbose"
	if got := RedactText(nextFlag); got != nextFlag {
		t.Fatalf("over-redacted subsequent flag:\n got: %q\nwant: %q", got, nextFlag)
	}

	privKey := "tool --private-key supersecretkey --out file.pem"
	gotPrivKey := RedactText(privKey)
	if strings.Contains(gotPrivKey, "supersecretkey") || !strings.Contains(gotPrivKey, "--out file.pem") {
		t.Fatalf("unexpected --private-key redaction: %q", gotPrivKey)
	}
}

func TestMiddlewareCapturesRedactedErrorSummary(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	rec := NewRecorder(logPath, "0.4.3+test")

	runReq := func(status int, body string) Event {
		t.Helper()
		h := rec.Middleware(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(status)
			_, _ = w.Write([]byte(body))
		}))
		req := httptest.NewRequest(http.MethodPost, "/v1/patch", nil)
		req.Header.Set(HeaderMeta, "sid=s1&seq=1&cver=0.4.3&op=patch")
		h.ServeHTTP(httptest.NewRecorder(), req)

		raw, err := os.ReadFile(logPath)
		if err != nil {
			t.Fatalf("read audit log: %v", err)
		}
		lines := strings.Split(strings.TrimSpace(string(raw)), "\n")
		var ev Event
		if err := json.Unmarshal([]byte(lines[len(lines)-1]), &ev); err != nil {
			t.Fatalf("unmarshal last event: %v", err)
		}
		return ev
	}

	ev409 := runReq(http.StatusConflict, `{"error":{"code":"ERR_CONFLICT","message":"not a directory"},"ok":false}`)
	if ev409.Err != "ERR_CONFLICT: not a directory" {
		t.Fatalf("409 ev.Err = %q, want %q", ev409.Err, "ERR_CONFLICT: not a directory")
	}

	ev422 := runReq(http.StatusUnprocessableEntity, `{"error":"Failed to find context --token topsecret"}`)
	if !strings.Contains(ev422.Err, "Failed to find context") || strings.Contains(ev422.Err, "topsecret") {
		t.Fatalf("422 ev.Err = %q, want redacted context failure", ev422.Err)
	}

	ev200 := runReq(http.StatusOK, `{"ok":true}`)
	if ev200.Err != "" {
		t.Fatalf("200 ev.Err = %q, want empty", ev200.Err)
	}
}

func TestAnalyzeFrictionRetriesFiltersNormalDevWorkflow(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	base := time.Date(2026, 12, 16, 12, 0, 0, 0, time.UTC)

	evs := []Event{
		// Normal TDD loop: pytest fails (200, exit=1) -> patch fixes code (not a retry).
		{TS: base.Format(time.RFC3339Nano), SID: "s1", Seq: 1, CWD: "projects/app", Op: "run-argv", CmdHead: ".venv/bin/pytest -q", HTTPStatus: 200, ExitCode: 1},
		{TS: base.Add(10 * time.Second).Format(time.RFC3339Nano), SID: "s1", Seq: 2, CWD: "projects/app", Op: "patch", CmdHead: "1 file(s): app.py", HTTPStatus: 200, ExitCode: 0},
		// Unrelated probe: which fails (200, exit=1) -> cat file (not a retry).
		{TS: base.Add(100 * time.Second).Format(time.RFC3339Nano), SID: "s1", Seq: 3, CWD: "projects/app", Op: "run-argv", CmdHead: "which pytest", HTTPStatus: 200, ExitCode: 1},
		{TS: base.Add(102 * time.Second).Format(time.RFC3339Nano), SID: "s1", Seq: 4, CWD: "projects/app", Op: "run-shell", CmdHead: "cat tests/foo.py", HTTPStatus: 200, ExitCode: 0},
		// True friction #1: devd HTTP 422 on patch -> retried 15s later.
		{TS: base.Add(200 * time.Second).Format(time.RFC3339Nano), SID: "s1", Seq: 5, CWD: "projects/app", Op: "patch", CmdHead: "1 file(s): app.py", HTTPStatus: 422, ExitCode: 1},
		{TS: base.Add(215 * time.Second).Format(time.RFC3339Nano), SID: "s1", Seq: 6, CWD: "projects/app", Op: "patch", CmdHead: "1 file(s): app.py", HTTPStatus: 200, ExitCode: 0},
		// True friction #2: same op + same cmd retried after exit=1.
		{TS: base.Add(300 * time.Second).Format(time.RFC3339Nano), SID: "s1", Seq: 7, CWD: "projects/app", Op: "run-argv", CmdHead: "git commit -F /tmp/msg", HTTPStatus: 200, ExitCode: 1},
		{TS: base.Add(310 * time.Second).Format(time.RFC3339Nano), SID: "s1", Seq: 8, CWD: "projects/app", Op: "run-argv", CmdHead: "git commit -F /tmp/msg", HTTPStatus: 200, ExitCode: 0},
	}

	var buf strings.Builder
	for _, ev := range evs {
		raw, _ := json.Marshal(ev)
		buf.Write(raw)
		buf.WriteByte('\n')
	}
	if err := os.WriteFile(logPath, []byte(buf.String()), 0o600); err != nil {
		t.Fatalf("write log: %v", err)
	}

	rep, err := Analyze(AnalyzeOptions{LogPath: logPath, Now: base.Add(time.Hour)})
	if err != nil {
		t.Fatalf("Analyze: %v", err)
	}
	if rep.FrictionRetries.Count != 2 {
		t.Fatalf("FrictionRetries.Count = %d, want 2 (clusters=%+v)", rep.FrictionRetries.Count, rep.FrictionRetries.Clusters)
	}
}

func TestAnalyzeJoinsGautoKindURLEpoch(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	gautoPath := filepath.Join(dir, "events.jsonl")
	now := time.Date(2026, 12, 15, 13, 0, 0, 0, time.UTC)

	ev := Event{
		TS:         now.Add(-30 * time.Minute).Format(time.RFC3339Nano),
		SID:        "a89cbd61451e5893",
		Seq:        1,
		CWD:        "projects/app",
		Op:         "run-argv",
		CmdHead:    "go test ./...",
		HTTPStatus: 200,
		ExitCode:   0,
	}
	rawEv, _ := json.Marshal(ev)
	if err := os.WriteFile(logPath, append(rawEv, '\n'), 0o600); err != nil {
		t.Fatalf("write audit log: %v", err)
	}

	// 2026-12-15T20:25:43+0800 == 2026-12-15T12:25:43Z (within 1h window before now=13:00Z)
	// 2026-12-15T18:00:00+0800 == 2026-12-15T10:00:00Z (outside 1h window, must be filtered by cutoff)
	gautoLines := strings.Join([]string{
		`{"ts":"2026-12-15T20:25:43+0800","epoch":1797337543.39,"kind":"auto_approved","url":"https://gemini.google.com/app/a89cbd61451e5893"}`,
		`{"ts":"2026-12-15T20:26:10+0800","epoch":1797337570.12,"kind":"auto_approved","url":"https://gemini.google.com/app/a89cbd61451e5893"}`,
		`{"ts":"2026-12-15T20:27:00+0800","kind":"remote_stall_refreshed","url":"https://gemini.google.com/app/a89cbd61451e5893"}`,
		`{"ts":"2026-12-15T18:00:00+0800","epoch":1797328800.0,"kind":"auto_approved","url":"https://gemini.google.com/app/a89cbd61451e5893"}`,
	}, "\n") + "\n"
	if err := os.WriteFile(gautoPath, []byte(gautoLines), 0o600); err != nil {
		t.Fatalf("write gauto log: %v", err)
	}

	rep, err := Analyze(AnalyzeOptions{
		LogPath:   logPath,
		GautoPath: gautoPath,
		Since:     time.Hour,
		Now:       now,
	})
	if err != nil {
		t.Fatalf("Analyze: %v", err)
	}
	if len(rep.Versions) != 1 {
		t.Fatalf("Versions len = %d, want 1", len(rep.Versions))
	}
	got := rep.Versions[0]
	if got.AutoApproved != 2 || got.RemoteStallRefreshed != 1 {
		t.Fatalf("version gauto stats = (auto=%d, stall=%d), want (2, 1)", got.AutoApproved, got.RemoteStallRefreshed)
	}
}

func TestAnalyzeSkipsConcurrentReadOnlyProbesAndAggregatesOutputCap(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	base := time.Date(2026, 12, 21, 12, 0, 0, 0, time.UTC)

	events := []Event{
		// Concurrent distinct read-only probes (0.1s apart, prev dur=200ms) -> NOT a retry
		{TS: base.Format(time.RFC3339Nano), SID: "s1", Seq: 1, CWD: "app", Op: "run-argv", CmdHead: "cat a.txt", HTTPStatus: 200, ExitCode: 1, DurMS: 200},
		{TS: base.Add(100 * time.Millisecond).Format(time.RFC3339Nano), SID: "s1", Seq: 2, CWD: "app", Op: "run-argv", CmdHead: "cat b.txt", HTTPStatus: 200, ExitCode: 0, DurMS: 50},
		// Fast sequential distinct read-only probe (<2s apart) -> NOT a retry
		{TS: base.Add(5 * time.Second).Format(time.RFC3339Nano), SID: "s1", Seq: 3, CWD: "app", Op: "run-argv", CmdHead: "curl https://a.example", HTTPStatus: 200, ExitCode: 7, DurMS: 100},
		{TS: base.Add(6 * time.Second).Format(time.RFC3339Nano), SID: "s1", Seq: 4, CWD: "app", Op: "run-argv", CmdHead: "curl https://b.example", HTTPStatus: 200, ExitCode: 0, DurMS: 100},
		// Genuine retry 5s after previous finished -> counts as 1
		{TS: base.Add(20 * time.Second).Format(time.RFC3339Nano), SID: "s1", Seq: 5, CWD: "app", Op: "run-argv", CmdHead: "go test ./...", HTTPStatus: 200, ExitCode: 1, DurMS: 500},
		{TS: base.Add(26 * time.Second).Format(time.RFC3339Nano), SID: "s1", Seq: 6, CWD: "app", Op: "run-argv", CmdHead: "go test ./...", HTTPStatus: 200, ExitCode: 0, DurMS: 400, Truncated: true, SpillBytes: 32768},
	}
	var buf strings.Builder
	for _, ev := range events {
		raw, _ := json.Marshal(ev)
		buf.Write(raw)
		buf.WriteByte('\n')
	}
	if err := os.WriteFile(logPath, []byte(buf.String()), 0o600); err != nil {
		t.Fatalf("write audit log: %v", err)
	}

	rep, err := Analyze(AnalyzeOptions{LogPath: logPath, Now: base.Add(time.Hour)})
	if err != nil {
		t.Fatalf("Analyze: %v", err)
	}
	if rep.FrictionRetries.Count != 1 {
		t.Fatalf("FrictionRetries.Count = %d, want 1 (clusters=%+v)", rep.FrictionRetries.Count, rep.FrictionRetries.Clusters)
	}
	if rep.OutputCap.TruncatedCalls != 1 || rep.OutputCap.TotalSpillBytes != 32768 {
		t.Fatalf("OutputCap = %+v, want {TruncatedCalls:1 TotalSpillBytes:32768}", rep.OutputCap)
	}
	if !strings.Contains(FormatReportText(rep), "[output_cap] truncated=1 spill_bytes=32768") {
		t.Fatalf("FormatReportText missing output_cap line:\n%s", FormatReportText(rep))
	}
}
