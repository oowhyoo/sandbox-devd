package auth_test

import (
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"devd/internal/auth"
	"devd/internal/config"
)

func TestMiddlewareWithAuditEmitsRateLimitedSanitizedDenial(t *testing.T) {
	cfgPath := filepath.Join(t.TempDir(), "config.json")
	if _, err := config.Init(cfgPath); err != nil {
		t.Fatalf("init: %v", err)
	}
	verifier, err := auth.NewDynamicVerifier(cfgPath, false)
	if err != nil {
		t.Fatalf("verifier: %v", err)
	}

	var got []auth.DenialEvent
	h := auth.MiddlewareWithAudit(verifier, func(ev auth.DenialEvent) {
		got = append(got, ev)
	}, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))

	origStderr := os.Stderr
	rPipe, wPipe, _ := os.Pipe()
	os.Stderr = wPipe
	t.Cleanup(func() { os.Stderr = origStderr })

	const canary = "secret-token-canary-9876"
	const querySecret = "leak=supersecretquery"
	for i := 0; i < 4; i++ {
		req := httptest.NewRequest(http.MethodPost, "http://127.0.0.1:19443/v1/runs?"+querySecret, nil)
		req.RemoteAddr = "127.0.0.1:54321"
		req.Header.Set("Authorization", "Bearer "+canary)
		req.Header.Set("CF-Connecting-IP", "203.0.113.42")
		req.Header.Set("X-Devctl-Telemetry", "not-parsed-at-all")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		if rec.Code != http.StatusUnauthorized {
			t.Fatalf("expected 401, got %d", rec.Code)
		}
	}

	_ = wPipe.Close()
	os.Stderr = origStderr
	loggedBytes, _ := io.ReadAll(rPipe)
	_ = rPipe.Close()
	logged := string(loggedBytes)

	if len(got) != 1 {
		t.Fatalf("expected 1 rate-limited denial event, got %d: %+v", len(got), got)
	}
	ev := got[0]
	if ev.Status != http.StatusUnauthorized {
		t.Fatalf("status = %d, want 401", ev.Status)
	}
	if ev.Reason != "invalid_static" {
		t.Fatalf("reason = %q, want invalid_static", ev.Reason)
	}
	if ev.PathClass != "/v1/runs" {
		t.Fatalf("path_class = %q, want /v1/runs", ev.PathClass)
	}
	if ev.ClientIP != "203.0.113.42" {
		t.Fatalf("client_ip = %q, want 203.0.113.42", ev.ClientIP)
	}
	if strings.Contains(logged, canary) || strings.Contains(logged, querySecret) {
		t.Fatalf("stderr leaked secret: %q", logged)
	}
	if !strings.Contains(logged, "devd: unauthorized request remote=127.0.0.1:54321 client_ip=203.0.113.42 path=/v1/runs reason=") {
		t.Fatalf("unexpected stderr format: %q", logged)
	}
}

func TestMiddlewareWithAuditClassifiesReasonsPathsAndClientIP(t *testing.T) {
	cfgPath := filepath.Join(t.TempDir(), "config.json")
	cfg, err := config.Init(cfgPath)
	if err != nil {
		t.Fatalf("init: %v", err)
	}
	verifier, err := auth.NewDynamicVerifier(cfgPath, false)
	if err != nil {
		t.Fatalf("verifier: %v", err)
	}
	expiredTok, err := auth.IssueToken(cfg.HMACSecretHex, time.Second, time.Now().Add(-time.Minute))
	if err != nil {
		t.Fatalf("issue expired token: %v", err)
	}

	cases := []struct {
		name       string
		remoteAddr string
		cfIP       string
		authHeader string
		path       string
		wantReason string
		wantPath   string
		wantIP     string
	}{
		{
			name:       "missing_bearer_unknown_path",
			remoteAddr: "127.0.0.1:1001",
			path:       "/.env?secret=abc",
			wantReason: "missing_bearer",
			wantPath:   "other",
		},
		{
			name:       "empty_bearer_jobs_subpath",
			remoteAddr: "127.0.0.1:1002",
			authHeader: "Bearer   ",
			path:       "/v1/jobs/job-12345",
			wantReason: "empty_bearer",
			wantPath:   "/v1/jobs",
		},
		{
			name:       "expired_session_token_loopback_ip",
			remoteAddr: "127.0.0.1:1003",
			cfIP:       "198.51.100.9",
			authHeader: "Bearer " + expiredTok,
			path:       "/v1/read?path=/etc/passwd",
			wantReason: "expired_token",
			wantPath:   "/v1/read",
			wantIP:     "198.51.100.9",
		},
		{
			name:       "non_loopback_drops_forwarded_ip",
			remoteAddr: "192.0.2.8:1234",
			cfIP:       "203.0.113.99",
			authHeader: "Bearer dvt1.bad",
			path:       "/v1/edit",
			wantReason: "malformed_token",
			wantPath:   "/v1/edit",
			wantIP:     "",
		},
		{
			name:       "invalid_forwarded_ip_rejected",
			remoteAddr: "127.0.0.1:1004",
			cfIP:       "not-an-ip",
			authHeader: "Bearer dvt1.1700000000.0123456789abcdef.00",
			path:       "/v1/write",
			wantReason: "bad_signature",
			wantPath:   "/v1/write",
			wantIP:     "",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var got auth.DenialEvent
			h := auth.MiddlewareWithAudit(verifier, func(ev auth.DenialEvent) {
				got = ev
			}, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
			}))
			req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:19443"+tc.path, nil)
			req.RemoteAddr = tc.remoteAddr
			if tc.cfIP != "" {
				req.Header.Set("CF-Connecting-IP", tc.cfIP)
			}
			if tc.authHeader != "" {
				req.Header.Set("Authorization", tc.authHeader)
			}
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, req)
			if rec.Code != http.StatusUnauthorized {
				t.Fatalf("status = %d, want 401", rec.Code)
			}
			if got.Reason != tc.wantReason {
				t.Fatalf("reason = %q, want %q", got.Reason, tc.wantReason)
			}
			if got.PathClass != tc.wantPath {
				t.Fatalf("path_class = %q, want %q", got.PathClass, tc.wantPath)
			}
			if got.ClientIP != tc.wantIP {
				t.Fatalf("client_ip = %q, want %q", got.ClientIP, tc.wantIP)
			}
		})
	}
}
