package patch

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"devd/internal/audit"
	"devd/internal/pathguard"
)

func readAuditEvents(t *testing.T, logPath string) []audit.Event {
	t.Helper()
	raw, err := os.ReadFile(logPath)
	if err != nil {
		t.Fatalf("read audit log: %v", err)
	}
	var out []audit.Event
	for _, line := range strings.Split(strings.TrimSpace(string(raw)), "\n") {
		if line == "" {
			continue
		}
		var ev audit.Event
		if err := json.Unmarshal([]byte(line), &ev); err != nil {
			t.Fatalf("unmarshal audit line %q: %v", line, err)
		}
		out = append(out, ev)
	}
	return out
}

func TestPatchHandlerEmitsStructuredQualityMetadata(t *testing.T) {
	home := t.TempDir()
	spillDir := t.TempDir()
	logPath := filepath.Join(t.TempDir(), "audit.jsonl")

	guard, err := pathguard.New(home, []string{home, spillDir})
	if err != nil {
		t.Fatalf("pathguard.New: %v", err)
	}
	h := NewHandlerWithSpillDir(guard, spillDir)
	rec := audit.NewRecorder(logPath, "0.5.0+test")

	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/write", h.HandleWrite)
	mux.HandleFunc("POST /v1/edit", h.HandleEdit)
	mux.HandleFunc("GET /v1/read", h.HandleRead)
	srv := rec.Middleware(mux)

	postJSON := func(path string, body any) *httptest.ResponseRecorder {
		raw, _ := json.Marshal(body)
		req := httptest.NewRequest(http.MethodPost, path, bytes.NewReader(raw))
		req.Header.Set("Content-Type", "application/json")
		rr := httptest.NewRecorder()
		srv.ServeHTTP(rr, req)
		return rr
	}
	get := func(url string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodGet, url, nil)
		rr := httptest.NewRecorder()
		srv.ServeHTTP(rr, req)
		return rr
	}

	target := filepath.Join(home, "sample.txt")
	// 1. write_file ok
	if rr := postJSON("/v1/write", WriteOptions{Path: target, Content: "alpha\nbeta\ngamma\n"}); rr.Code != 200 {
		t.Fatalf("write ok status=%d body=%s", rr.Code, rr.Body.String())
	}
	// 2. write_file conflict
	if rr := postJSON("/v1/write", WriteOptions{Path: target, Content: "dup\n"}); rr.Code != 409 {
		t.Fatalf("write conflict status=%d body=%s", rr.Code, rr.Body.String())
	}
	// 3. edit_file tier 1 (exact)
	if rr := postJSON("/v1/edit", EditOptions{Path: target, Edits: []EditBlock{{Target: "alpha", Replacement: "ALPHA"}}}); rr.Code != 200 {
		t.Fatalf("edit tier1 status=%d body=%s", rr.Code, rr.Body.String())
	}
	// 4. edit_file tier 3 (trim both)
	if rr := postJSON("/v1/edit", EditOptions{Path: target, Edits: []EditBlock{{Target: "   beta   ", Replacement: "BETA"}}}); rr.Code != 200 {
		t.Fatalf("edit tier3 status=%d body=%s", rr.Code, rr.Body.String())
	}
	// 5. edit_file match error
	if rr := postJSON("/v1/edit", EditOptions{Path: target, Edits: []EditBlock{{Target: "nonexistent", Replacement: "x"}}}); rr.Code != 422 {
		t.Fatalf("edit mismatch status=%d body=%s", rr.Code, rr.Body.String())
	}
	// 6. edit_file parse error (empty edits)
	if rr := postJSON("/v1/edit", EditOptions{Path: target}); rr.Code != 400 {
		t.Fatalf("edit parse status=%d body=%s", rr.Code, rr.Body.String())
	}

	// 7. read_file normal (truncated with next_line)
	bigFile := filepath.Join(home, "big.txt")
	var bigContent strings.Builder
	for i := 0; i < 250; i++ {
		bigContent.WriteString("SECRET_LINE_CONTENT\n")
	}
	if err := os.WriteFile(bigFile, []byte(bigContent.String()), 0o644); err != nil {
		t.Fatalf("write big file: %v", err)
	}
	if rr := get("/v1/read?path=" + bigFile + "&start=1&end=5"); rr.Code != 200 {
		t.Fatalf("read big status=%d body=%s", rr.Code, rr.Body.String())
	}

	// 8. read_file spill readback
	spillPath := filepath.Join(spillDir, "stdout-abc12345.log")
	if err := os.WriteFile(spillPath, []byte("SPILL_SECRET_BODY\nline2\n"), 0o600); err != nil {
		t.Fatalf("write spill file: %v", err)
	}
	if rr := get("/v1/read?path=" + spillPath); rr.Code != 200 {
		t.Fatalf("read spill status=%d body=%s", rr.Code, rr.Body.String())
	}

	rawAudit, _ := os.ReadFile(logPath)
	if strings.Contains(string(rawAudit), "SECRET_LINE_CONTENT") || strings.Contains(string(rawAudit), "SPILL_SECRET_BODY") {
		t.Fatalf("audit log leaked file content:\n%s", string(rawAudit))
	}

	evs := readAuditEvents(t, logPath)
	if len(evs) != 8 {
		t.Fatalf("expected 8 audit events, got %d", len(evs))
	}
	if evs[0].FileErr != audit.FileErrNone {
		t.Fatalf("evs[0] write ok FileErr=%q, want none", evs[0].FileErr)
	}
	if evs[1].FileErr != audit.FileErrConflict {
		t.Fatalf("evs[1] write conflict FileErr=%q, want conflict", evs[1].FileErr)
	}
	if evs[2].MatchTier != 1 || evs[2].FileErr != audit.FileErrNone {
		t.Fatalf("evs[2] edit tier1 got tier=%d err=%q", evs[2].MatchTier, evs[2].FileErr)
	}
	if evs[3].MatchTier != 3 || evs[3].FileErr != audit.FileErrNone {
		t.Fatalf("evs[3] edit tier3 got tier=%d err=%q", evs[3].MatchTier, evs[3].FileErr)
	}
	if evs[4].FileErr != audit.FileErrMatch {
		t.Fatalf("evs[4] edit match FileErr=%q, want match", evs[4].FileErr)
	}
	if evs[5].FileErr != audit.FileErrParse {
		t.Fatalf("evs[5] edit parse FileErr=%q, want parse", evs[5].FileErr)
	}
	if evs[6].ReadLines != 5 || evs[6].ReadBytes <= 0 || !evs[6].SliceTruncated || evs[6].ContinueMode != audit.ContinueNextLine || evs[6].SpillReadback {
		t.Fatalf("evs[6] read big unexpected: %+v", evs[6])
	}
	if !evs[7].SpillReadback || evs[7].SpillID != "abc12345" || evs[7].ContinueMode != audit.ContinueNone || evs[7].ReadLines != 2 {
		t.Fatalf("evs[7] read spill unexpected: %+v", evs[7])
	}
}
