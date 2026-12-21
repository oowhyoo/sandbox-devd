//go:build !windows

package runner

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"devd/internal/audit"
	"devd/internal/pathguard"
)

func readRunnerAuditEvents(t *testing.T, logPath string) []audit.Event {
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
			t.Fatalf("unmarshal audit line: %v", err)
		}
		out = append(out, ev)
	}
	return out
}

func TestRunnerEmitsSpillIDAndTermReasons(t *testing.T) {
	home := t.TempDir()
	spillDir := t.TempDir()
	logPath := filepath.Join(t.TempDir(), "audit.jsonl")

	guard, err := pathguard.New(home, []string{home, spillDir})
	if err != nil {
		t.Fatalf("pathguard.New: %v", err)
	}
	rec := audit.NewRecorder(logPath, "0.5.0+test")
	h := rec.Middleware(NewHandlerWithSpillDir(guard, spillDir))

	runSpec := func(ctx context.Context, spec Spec) *httptest.ResponseRecorder {
		raw, _ := json.Marshal(spec)
		req := httptest.NewRequest(http.MethodPost, "/v1/runs", bytes.NewReader(raw)).WithContext(ctx)
		req.Header.Set("Content-Type", "application/json")
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, req)
		return rr
	}

	// 1. Spilled normal exit
	maxOut := 200
	rrSpill := runSpec(context.Background(), Spec{
		Shell:          "yes '0123456789' | head -n 100",
		MaxOutputBytes: &maxOut,
	})
	if rrSpill.Code != 200 {
		t.Fatalf("spill run status=%d body=%s", rrSpill.Code, rrSpill.Body.String())
	}

	// 2. Timeout
	runSpec(context.Background(), Spec{
		Shell:      "sleep 5",
		TimeoutSec: 1,
	})

	// 3. Signal kill
	runSpec(context.Background(), Spec{
		Shell: "kill -TERM $$",
	})

	// 4. Client cancellation (no NDJSON exited frame emitted)
	ctx, cancel := context.WithCancel(context.Background())
	go func() {
		time.Sleep(150 * time.Millisecond)
		cancel()
	}()
	runSpec(ctx, Spec{
		Shell:      "sleep 5",
		TimeoutSec: 10,
	})

	evs := readRunnerAuditEvents(t, logPath)
	if len(evs) != 4 {
		t.Fatalf("expected 4 audit events, got %d", len(evs))
	}

	if !evs[0].Truncated || evs[0].SpillID == "" || evs[0].TermReason != audit.TermExit || evs[0].ExitSig != 0 {
		t.Fatalf("evs[0] spill exit unexpected: %+v", evs[0])
	}
	// Verify spill_id matches a file in spillDir.
	expectedSpill := filepath.Join(spillDir, "stdout-"+evs[0].SpillID+".log")
	if _, err := os.Stat(expectedSpill); err != nil {
		t.Fatalf("expected spill file %s to exist: %v", expectedSpill, err)
	}
	if evs[1].TermReason != audit.TermTimeout || evs[1].ExitCode != 124 {
		t.Fatalf("evs[1] timeout unexpected: %+v", evs[1])
	}
	if evs[2].TermReason != audit.TermSignal || evs[2].ExitSig != 15 {
		t.Fatalf("evs[2] signal unexpected: %+v", evs[2])
	}
	if evs[3].TermReason != audit.TermCanceled {
		t.Fatalf("evs[3] canceled unexpected: %+v", evs[3])
	}
}
