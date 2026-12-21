package main

import (
	"net/http"
	"net/http/httptest"
	"net/url"
	"regexp"
	"strconv"
	"sync"
	"testing"
)

func TestReqIDGenerationAndTelemetryHeaders(t *testing.T) {
	t.Setenv("DEVCTL_STATE_DIR", t.TempDir())
	t.Setenv("DEVCTL_BATCH_ID", "batch-test-7")

	reHex16 := regexp.MustCompile(`^[0-9a-f]{16}$`)
	id1 := newReqID()
	id2 := newReqID()
	if !reHex16.MatchString(id1) || !reHex16.MatchString(id2) {
		t.Fatalf("expected 16-hex req_ids, got %q and %q", id1, id2)
	}
	if id1 == id2 {
		t.Fatalf("expected distinct req_ids, both %q", id1)
	}

	resetInvocationReqID()
	h1 := make(http.Header)
	applyTelemetryHeaders(h1, "status", false)
	h2 := make(http.Header)
	applyTelemetryHeaders(h2, "status", false)

	gotID := h1.Get(hdrReqID)
	if !reHex16.MatchString(gotID) {
		t.Fatalf("hdrReqID = %q, want 16-hex", gotID)
	}
	if h2.Get(hdrReqID) != gotID {
		t.Fatalf("expected invocation req_id reuse: %q vs %q", gotID, h2.Get(hdrReqID))
	}

	vals, err := url.ParseQuery(h1.Get(hdrTelemetryMeta))
	if err != nil {
		t.Fatalf("parse X-Devctl-Meta: %v", err)
	}
	sentMS, err := strconv.ParseInt(vals.Get("client_sent_ms"), 10, 64)
	if err != nil || sentMS <= 0 {
		t.Fatalf("invalid client_sent_ms=%q err=%v", vals.Get("client_sent_ms"), err)
	}
	if vals.Get("batch_id") != "batch-test-7" {
		t.Fatalf("batch_id=%q, want batch-test-7", vals.Get("batch_id"))
	}
}

func TestPoolDaemonReusesReqIDAcrossRetries(t *testing.T) {
	t.Setenv("DEVCTL_STATE_DIR", t.TempDir())

	var mu sync.Mutex
	var seenReqIDs []string
	var seenRetries []string

	ep1 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		vals, _ := url.ParseQuery(r.Header.Get(hdrTelemetryMeta))
		mu.Lock()
		seenReqIDs = append(seenReqIDs, r.Header.Get(hdrReqID))
		seenRetries = append(seenRetries, vals.Get("retries"))
		mu.Unlock()
		w.WriteHeader(http.StatusBadGateway)
	}))
	defer ep1.Close()

	ep2 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		vals, _ := url.ParseQuery(r.Header.Get(hdrTelemetryMeta))
		mu.Lock()
		seenReqIDs = append(seenReqIDs, r.Header.Get(hdrReqID))
		seenRetries = append(seenRetries, vals.Get("retries"))
		mu.Unlock()
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer ep2.Close()

	cfg := &ClientConfig{URLs: []string{ep1.URL, ep2.URL}, Token: "tok-test"}
	d := newPoolDaemon(cfg)

	req := httptest.NewRequest(http.MethodGet, "http://unix/v1/health", nil)
	applyTelemetryHeaders(req.Header, "status", false)
	wantReqID := req.Header.Get(hdrReqID)

	rec := httptest.NewRecorder()
	d.proxyUpstream(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("proxyUpstream status = %d, want 200", rec.Code)
	}

	mu.Lock()
	defer mu.Unlock()
	if len(seenReqIDs) < 2 {
		t.Fatalf("expected at least 2 attempts (retry on 502), got %d", len(seenReqIDs))
	}
	for i, got := range seenReqIDs {
		if got != wantReqID {
			t.Fatalf("attempt %d req_id = %q, want %q", i, got, wantReqID)
		}
	}
	if seenRetries[0] != "0" || seenRetries[1] != "1" {
		t.Fatalf("unexpected retries sequence: %v", seenRetries)
	}
}
