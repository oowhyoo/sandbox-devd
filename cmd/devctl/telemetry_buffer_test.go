package main

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

func decodeHeaderBatch(t *testing.T, hdr string) telemetryBatch {
	t.Helper()
	raw, err := base64.RawURLEncoding.DecodeString(hdr)
	if err != nil {
		t.Fatalf("decode header: %v", err)
	}
	var batch telemetryBatch
	if err := json.Unmarshal(raw, &batch); err != nil {
		t.Fatalf("unmarshal batch: %v", err)
	}
	return batch
}

func TestTelemetryBufferRingCapAndHeaderSplit(t *testing.T) {
	cacheDir := t.TempDir()
	t.Setenv("XDG_CACHE_HOME", cacheDir)

	now := time.Now().UnixMilli()
	for i := 0; i < 60; i++ {
		appendTelemetryItem(telemetryItem{
			ID:          fmt.Sprintf("item-%03d", i),
			K:           "timing",
			Op:          "run-shell",
			ReqID:       fmt.Sprintf("%016x", i),
			ClientDurMS: int64(10 + i),
			DialMS:      0,
			AtMS:        now + int64(i),
		})
	}

	// File must be capped at <= 50 items and <= 16 KiB.
	bufPath := telemetryBufferPath()
	info, err := os.Stat(bufPath)
	if err != nil {
		t.Fatalf("stat buffer: %v", err)
	}
	if info.Size() > telBufferMaxBytes {
		t.Fatalf("buffer size = %d > %d", info.Size(), telBufferMaxBytes)
	}

	hdr, claimed := claimTelemetryHeader()
	if len(hdr) > telHeaderMaxBytes {
		t.Fatalf("header len = %d > %d", len(hdr), telHeaderMaxBytes)
	}
	if len(claimed) == 0 || len(claimed) > 50 {
		t.Fatalf("unexpected claimed count: %d", len(claimed))
	}
	batch := decodeHeaderBatch(t, hdr)
	if batch.V != 1 || len(batch.Items) != len(claimed) {
		t.Fatalf("batch mismatch: v=%d len=%d claimed=%d", batch.V, len(batch.Items), len(claimed))
	}
	// Oldest items (0..9) must have been dropped; newest (item-059) must be present.
	foundNewest := false
	for _, it := range batch.Items {
		if it.ID == "item-000" {
			t.Fatalf("expected oldest item-000 to be dropped")
		}
		if it.ID == "item-059" {
			foundNewest = true
		}
	}
	if !foundNewest {
		t.Fatalf("expected newest item-059 in claimed batch")
	}
}

func TestTelemetryBufferClaimRestoreAndCommit(t *testing.T) {
	t.Setenv("XDG_CACHE_HOME", t.TempDir())
	now := time.Now().UnixMilli()
	appendTelemetryItem(telemetryItem{ID: "keep-1", K: "timing", Op: "status", ClientDurMS: 25, AtMS: now})

	hdr1, claimed1 := claimTelemetryHeader()
	if hdr1 == "" || len(claimed1) != 1 {
		t.Fatalf("expected 1 claimed item, got %d", len(claimed1))
	}
	// While claimed, second claim sees empty buffer.
	if hdr2, claimed2 := claimTelemetryHeader(); hdr2 != "" || len(claimed2) != 0 {
		t.Fatalf("expected empty buffer while claimed, got %d", len(claimed2))
	}
	// Restore on transport failure puts it back.
	restoreTelemetryItems(claimed1)
	hdr3, claimed3 := claimTelemetryHeader()
	if hdr3 == "" || len(claimed3) != 1 || claimed3[0].ID != "keep-1" {
		t.Fatalf("expected keep-1 restored, got %+v", claimed3)
	}
	// Without restore (committed after HTTP response), buffer stays empty.
	if hdr4, _ := claimTelemetryHeader(); hdr4 != "" {
		t.Fatalf("expected committed buffer to be empty, got %q", hdr4)
	}
}

func TestTelemetryBufferSymlinkAndReadOnlyFailOpen(t *testing.T) {
	cacheDir := t.TempDir()
	t.Setenv("XDG_CACHE_HOME", cacheDir)

	devctlDir := filepath.Join(cacheDir, "devctl")
	if err := os.MkdirAll(devctlDir, 0o700); err != nil {
		t.Fatalf("mkdir: %v", err)
	}
	target := filepath.Join(t.TempDir(), "victim.jsonl")
	_ = os.WriteFile(target, []byte("original\n"), 0o600)
	if err := os.Symlink(target, filepath.Join(devctlDir, "telemetry.jsonl")); err == nil {
		appendTelemetryItem(telemetryItem{ID: "sym-1", K: "timing", Op: "status", ClientDurMS: 10, AtMS: time.Now().UnixMilli()})
		raw, _ := os.ReadFile(target)
		if string(raw) != "original\n" {
			t.Fatalf("symlink target was modified: %q", string(raw))
		}
		if hdr, _ := claimTelemetryHeader(); hdr != "" {
			t.Fatalf("expected empty claim on symlink buffer, got %q", hdr)
		}
	}

	// Unwritable path (file where directory should be).
	blocker := filepath.Join(t.TempDir(), "not-a-dir")
	_ = os.WriteFile(blocker, []byte("x"), 0o400)
	t.Setenv("XDG_CACHE_HOME", blocker)
	appendTelemetryItem(telemetryItem{ID: "ro-1", K: "timing", Op: "status", ClientDurMS: 10, AtMS: time.Now().UnixMilli()})
	if hdr, _ := claimTelemetryHeader(); hdr != "" {
		t.Fatalf("expected fail-open empty claim on unwritable path")
	}
}

func TestTelemetryBufferConcurrentClaimsNoDuplicates(t *testing.T) {
	t.Setenv("XDG_CACHE_HOME", t.TempDir())
	now := time.Now().UnixMilli()
	const total = 40
	for i := 0; i < total; i++ {
		appendTelemetryItem(telemetryItem{ID: fmt.Sprintf("c-%d", i), K: "timing", Op: "status", ClientDurMS: 5, AtMS: now + int64(i)})
	}

	var mu sync.Mutex
	seen := map[string]int{}
	var wg sync.WaitGroup
	for g := 0; g < 8; g++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for {
				_, claimed := claimTelemetryHeader()
				if len(claimed) == 0 {
					return
				}
				mu.Lock()
				for _, it := range claimed {
					seen[it.ID]++
				}
				mu.Unlock()
			}
		}()
	}
	wg.Wait()
	if len(seen) != total {
		t.Fatalf("claimed %d unique items, want %d", len(seen), total)
	}
	for id, cnt := range seen {
		if cnt != 1 {
			t.Fatalf("item %s claimed %d times, want 1", id, cnt)
		}
	}
}

func TestPoolDaemonMeasuresAndRelaysDialMS(t *testing.T) {
	t.Setenv("DEVCTL_STATE_DIR", t.TempDir())
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer srv.Close()

	cfg := &ClientConfig{URLs: []string{srv.URL}, Token: "tok-test"}
	d := newPoolDaemon(cfg)
	defer d.closeAll()

	// First request establishes connection -> header present and >= 0.
	rec1 := httptest.NewRecorder()
	d.proxyUpstream(rec1, httptest.NewRequest(http.MethodGet, "http://unix/v1/health", nil))
	if rec1.Code != http.StatusOK {
		t.Fatalf("first status = %d", rec1.Code)
	}
	v1 := rec1.Header().Get(hdrDialMS)
	if n1, err := strconv.ParseInt(v1, 10, 64); err != nil || n1 < 0 {
		t.Fatalf("invalid first %s = %q (err=%v)", hdrDialMS, v1, err)
	}

	// Second request reuses keep-alive connection -> dial_ms == 0.
	rec2 := httptest.NewRecorder()
	d.proxyUpstream(rec2, httptest.NewRequest(http.MethodGet, "http://unix/v1/health", nil))
	if rec2.Code != http.StatusOK {
		t.Fatalf("second status = %d", rec2.Code)
	}
	if v2 := rec2.Header().Get(hdrDialMS); v2 != "0" {
		t.Fatalf("expected reused keep-alive %s=0, got %q", hdrDialMS, v2)
	}
}

func TestNormalizeRemotePathTracksAutoTilde(t *testing.T) {
	t.Setenv("DEVCTL_STATE_DIR", t.TempDir())
	t.Setenv("DEVCTL_AUTO_TILDE", "1")
	home, err := os.UserHomeDir()
	if err != nil || home == "" || home == "/" {
		t.Skip("no usable home dir")
	}
	resetInvocationState()
	saveRemoteHome("/other/remote/home")
	got := normalizeRemotePath(strings.TrimRight(home, "/") + "/file.txt")
	if got != "~/file.txt" {
		t.Fatalf("normalizeRemotePath = %q, want ~/file.txt", got)
	}
	if !currentInvocationMeta().AutoTilde {
		t.Fatalf("expected AutoTilde=true after rewrite")
	}
}

func TestRecordCompletedTimingIncludesStreamingBodyDuration(t *testing.T) {
	t.Setenv("XDG_CACHE_HOME", t.TempDir())
	resetInvocationState()
	resp := &http.Response{
		StatusCode: http.StatusOK,
		Header:     http.Header{hdrDialMS: []string{"12"}},
	}
	dialMS, ok := settleTelemetryBatch("run-shell", resp, nil)
	if !ok || dialMS != 12 {
		t.Fatalf("settleTelemetryBatch = (%d, %v), want (12, true)", dialMS, ok)
	}
	// Simulate streaming response body read after headers arrived.
	time.Sleep(35 * time.Millisecond)
	recordCompletedTiming("run-shell", dialMS)

	hdr, claimed := claimTelemetryHeader()
	if hdr == "" || len(claimed) != 1 {
		t.Fatalf("expected 1 timing item, got %d", len(claimed))
	}
	if claimed[0].ClientDurMS < 30 {
		t.Fatalf("client_dur_ms = %d, want >= 30 (must include post-header body duration)", claimed[0].ClientDurMS)
	}
	if claimed[0].DialMS != 12 || claimed[0].Op != "run-shell" {
		t.Fatalf("unexpected timing item: %+v", claimed[0])
	}
}

func TestExcludedTelemetryOpsSkipReqIDAndTiming(t *testing.T) {
	t.Setenv("XDG_CACHE_HOME", t.TempDir())
	resetInvocationState()
	for _, op := range []string{"job-start", "job-list", "job-logs", "job-wait", "job-cancel", "logs", "cancel"} {
		h := http.Header{}
		applyTelemetryHeaders(h, op, false)
		if got := h.Get(hdrReqID); got != "" {
			t.Fatalf("op=%s should omit %s, got %q", op, hdrReqID, got)
		}
		recordCompletedTiming(op, 5)
	}
	if hdr, claimed := claimTelemetryHeader(); hdr != "" || len(claimed) != 0 {
		t.Fatalf("excluded ops must not buffer timing, got %d items", len(claimed))
	}
}

func TestSharedBufferStampsPerInvocationSID(t *testing.T) {
	t.Setenv("XDG_CACHE_HOME", t.TempDir())
	origWD, err := os.Getwd()
	if err != nil {
		t.Fatalf("getwd: %v", err)
	}
	defer func() { _ = os.Chdir(origWD) }()
	_ = os.Chdir(t.TempDir())

	t.Setenv("DEVCTL_SESSION", "sess_alpha")
	t.Setenv("DEVCTL_TAG", "tag_alpha")
	resetInvocationState()
	recordCompletedTiming("read_file", 3)

	t.Setenv("DEVCTL_SESSION", "sess_beta")
	t.Setenv("DEVCTL_TAG", "tag_beta")
	resetInvocationState()
	recordClientFailure("run-argv", errCatTimeout)

	hdr, claimed := claimTelemetryHeader()
	if hdr == "" || len(claimed) != 2 {
		t.Fatalf("expected 2 buffered items across sessions, got %d", len(claimed))
	}
	if claimed[0].SID != "sess_alpha" || claimed[0].Tag != "tag_alpha" {
		t.Fatalf("item[0] lost origin session identity: %+v", claimed[0])
	}
	if claimed[1].SID != "sess_beta" || claimed[1].Tag != "tag_beta" {
		t.Fatalf("item[1] lost origin session identity: %+v", claimed[1])
	}
}
