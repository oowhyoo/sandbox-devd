package main

import (
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"
)

func TestHedgedGETSkipsLongPollAndStreamingPull(t *testing.T) {
	t.Setenv("DEVCTL_STATE_DIR", t.TempDir())
	t.Setenv("DEVCTL_HEDGE_DELAY_MS", "40")

	var secondaryJobLogsHits atomic.Int32
	var secondaryArtifactsHits atomic.Int32
	var secondaryReadHits atomic.Int32

	primary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-time.After(140 * time.Millisecond):
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"from":"primary"}`))
		case <-r.Context().Done():
		}
	}))
	defer primary.Close()

	secondary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.URL.Path == "/v1/jobs/job-123/logs":
			secondaryJobLogsHits.Add(1)
		case r.URL.Path == "/v1/artifacts":
			secondaryArtifactsHits.Add(1)
		case r.URL.Path == "/v1/read":
			secondaryReadHits.Add(1)
		}
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"from":"secondary"}`))
	}))
	defer secondary.Close()

	d := newPoolDaemon(&ClientConfig{
		URLs:  []string{primary.URL, secondary.URL},
		Token: "tok",
	})
	defer d.closeAll()

	// 1. Long-poll job logs MUST NOT fire a hedged request.
	recLogs := httptest.NewRecorder()
	d.proxyUpstream(recLogs, httptest.NewRequest(http.MethodGet, "http://unix/v1/jobs/job-123/logs?wait=30", nil))
	if recLogs.Code != http.StatusOK || secondaryJobLogsHits.Load() != 0 {
		t.Fatalf("job-logs-poll status=%d secondaryHits=%d, want 200 and 0", recLogs.Code, secondaryJobLogsHits.Load())
	}

	// 2. Streaming archive pull (/v1/artifacts) MUST NOT fire a hedged request.
	recPull := httptest.NewRecorder()
	d.proxyUpstream(recPull, httptest.NewRequest(http.MethodGet, "http://unix/v1/artifacts?path=/tmp/big.tar", nil))
	if recPull.Code != http.StatusOK || secondaryArtifactsHits.Load() != 0 {
		t.Fatalf("pull status=%d secondaryHits=%d, want 200 and 0", recPull.Code, secondaryArtifactsHits.Load())
	}

	// 3. Fast idempotent read (/v1/read) MUST still hedge.
	recRead := httptest.NewRecorder()
	d.proxyUpstream(recRead, httptest.NewRequest(http.MethodGet, "http://unix/v1/read?path=a", nil))
	if recRead.Code != http.StatusOK || secondaryReadHits.Load() != 1 {
		t.Fatalf("read_file status=%d secondaryHits=%d, want 200 and 1", recRead.Code, secondaryReadHits.Load())
	}
}
