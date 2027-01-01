package main

import (
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"
)

func TestFetchReadWithWaitEmitsSingleTelemetryAndMarksWaitPolls(t *testing.T) {
	var (
		mu             sync.Mutex
		attempts       int
		waitPollParams []string
		piggybackedCnt int
	)

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/health" || r.URL.Path == "/healthz" {
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"ok":true}`)
			return
		}
		if r.URL.Path != "/v1/read" {
			http.Error(w, "unexpected route", http.StatusNotFound)
			return
		}
		mu.Lock()
		attempts++
		cur := attempts
		waitPollParams = append(waitPollParams, r.URL.Query().Get("wait_poll"))
		if rawTel := r.Header.Get(hdrTelemetry); rawTel != "" {
			if dec, err := base64.RawURLEncoding.DecodeString(rawTel); err == nil {
				var batch telemetryBatch
				if err := json.Unmarshal(dec, &batch); err == nil {
					for _, item := range batch.Items {
						if item.K == "timing" {
							piggybackedCnt++
						}
					}
				}
			}
		}
		mu.Unlock()

		if cur < 4 {
			w.WriteHeader(http.StatusNotFound)
			_, _ = io.WriteString(w, `{"error":"not found"}`)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = io.WriteString(w, `{"path":"out.json","content":"ok\n"}`)
	}))
	defer srv.Close()

	cfgFile := filepath.Join(t.TempDir(), "client.json")
	rawCfg := `{"base_url":"` + srv.URL + `","token":"tok"}`
	if err := os.WriteFile(cfgFile, []byte(rawCfg), 0o600); err != nil {
		t.Fatalf("write config: %v", err)
	}
	t.Setenv("DEVCTL_CONFIG", cfgFile)
	t.Setenv("DEVCTL_STATE_DIR", t.TempDir())
	t.Setenv("DEVCTL_NO_SELF_UPDATE", "1")
	t.Setenv("XDG_CACHE_HOME", t.TempDir())
	resetInvocationState()

	doneCh := make(chan int, 1)
	go func() { doneCh <- runPoolDaemon() }()
	waitForPoolPing(t, 2*time.Second)
	t.Cleanup(func() {
		_ = stopPoolDaemon()
		select {
		case <-doneCh:
		case <-time.After(2 * time.Second):
		}
	})

	q := url.Values{}
	q.Set("path", "out.json")
	status, _, err := fetchReadWithWait(q, 5)
	if err != nil || status != http.StatusOK {
		t.Fatalf("fetchReadWithWait got status=%d err=%v, want 200 nil", status, err)
	}

	_, remaining := claimTelemetryHeader()
	remainingTimings := 0
	for _, item := range remaining {
		if item.K == "timing" {
			remainingTimings++
		}
	}

	mu.Lock()
	defer mu.Unlock()
	if attempts != 4 {
		t.Fatalf("attempts = %d, want 4", attempts)
	}
	if piggybackedCnt != 0 {
		t.Fatalf("intermediate --wait polls piggybacked %d timing items, want 0", piggybackedCnt)
	}
	if totalTimings := piggybackedCnt + remainingTimings; totalTimings != 1 {
		t.Fatalf("total client_timing items emitted = %d (piggybacked=%d remaining=%d), want exactly 1",
			totalTimings, piggybackedCnt, remainingTimings)
	}
	if waitPollParams[0] != "" {
		t.Fatalf("initial attempt wait_poll = %q, want empty", waitPollParams[0])
	}
	for i := 1; i < len(waitPollParams); i++ {
		if waitPollParams[i] != "1" {
			t.Fatalf("poll attempt %d wait_poll = %q, want \"1\"", i, waitPollParams[i])
		}
	}
}
