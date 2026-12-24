package auth_test

import (
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"devd/internal/auth"
	"devd/internal/config"
)

func TestMiddlewareRateLimitsUnauthorizedStderrWithoutSecretLeak(t *testing.T) {
	cfgPath := filepath.Join(t.TempDir(), "config.json")
	if _, err := config.Init(cfgPath); err != nil {
		t.Fatalf("init: %v", err)
	}
	verifier, err := auth.NewDynamicVerifier(cfgPath, false)
	if err != nil {
		t.Fatalf("verifier: %v", err)
	}
	h := auth.Middleware(verifier, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	origStderr := os.Stderr
	rPipe, wPipe, _ := os.Pipe()
	os.Stderr = wPipe
	t.Cleanup(func() { os.Stderr = origStderr })

	const canary = "super-secret-canary-token-xyz"
	for i := 0; i < 5; i++ {
		req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:19443/v1/health", nil)
		req.RemoteAddr = "127.0.0.1:54321"
		req.Header.Set("Authorization", "Bearer "+canary)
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
	want := "devd: unauthorized request remote=127.0.0.1:54321 path=/v1/health reason="
	if strings.Contains(logged, canary) || strings.Count(logged, want) != 1 {
		t.Fatalf("unexpected stderr log: %q", logged)
	}
}

func TestMiddlewareLogsForwardedClientIPOnlyFromLoopback(t *testing.T) {
	cfgPath := filepath.Join(t.TempDir(), "config.json")
	if _, err := config.Init(cfgPath); err != nil {
		t.Fatalf("init: %v", err)
	}
	verifier, err := auth.NewDynamicVerifier(cfgPath, false)
	if err != nil {
		t.Fatalf("verifier: %v", err)
	}

	cases := []struct {
		name       string
		remoteAddr string
		cfIP       string
		xff        string
		wantSubstr string
		forbid     string
	}{
		{
			name:       "loopback_cf_ip",
			remoteAddr: "127.0.0.1:45678",
			cfIP:       "203.0.113.10",
			xff:        "198.51.100.2, 127.0.0.1",
			wantSubstr: "remote=127.0.0.1:45678 client_ip=203.0.113.10 path=/.env",
		},
		{
			name:       "loopback_xff_first",
			remoteAddr: "127.0.0.1:45679",
			xff:        "198.51.100.7, 10.0.0.1",
			wantSubstr: "remote=127.0.0.1:45679 client_ip=198.51.100.7 path=/.env",
		},
		{
			name:       "non_loopback_ignores_headers",
			remoteAddr: "192.0.2.5:12345",
			cfIP:       "203.0.113.99",
			wantSubstr: "remote=192.0.2.5:12345 path=/.env",
			forbid:     "client_ip=",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			h := auth.Middleware(verifier, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(http.StatusOK)
			}))
			origStderr := os.Stderr
			rPipe, wPipe, _ := os.Pipe()
			os.Stderr = wPipe
			t.Cleanup(func() { os.Stderr = origStderr })

			req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:19443/.env", nil)
			req.RemoteAddr = tc.remoteAddr
			if tc.cfIP != "" {
				req.Header.Set("CF-Connecting-IP", tc.cfIP)
			}
			if tc.xff != "" {
				req.Header.Set("X-Forwarded-For", tc.xff)
			}
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, req)
			_ = wPipe.Close()
			os.Stderr = origStderr
			loggedBytes, _ := io.ReadAll(rPipe)
			_ = rPipe.Close()
			logged := string(loggedBytes)
			if !strings.Contains(logged, tc.wantSubstr) {
				t.Fatalf("stderr = %q, want substring %q", logged, tc.wantSubstr)
			}
			if tc.forbid != "" && strings.Contains(logged, tc.forbid) {
				t.Fatalf("stderr = %q, should not contain %q", logged, tc.forbid)
			}
		})
	}
}

func TestMiddlewareSanitizesAndTruncatesUnauthorizedPath(t *testing.T) {
	cfgPath := filepath.Join(t.TempDir(), "config.json")
	if _, err := config.Init(cfgPath); err != nil {
		t.Fatalf("init: %v", err)
	}
	verifier, err := auth.NewDynamicVerifier(cfgPath, false)
	if err != nil {
		t.Fatalf("verifier: %v", err)
	}
	h := auth.Middleware(verifier, http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	origStderr := os.Stderr
	rPipe, wPipe, _ := os.Pipe()
	os.Stderr = wPipe
	t.Cleanup(func() { os.Stderr = origStderr })

	req := httptest.NewRequest(http.MethodGet, "http://127.0.0.1:19443/probe", nil)
	req.URL.Path = "/probe\nline2\u2028" + strings.Repeat("x", 200)
	req.RemoteAddr = "127.0.0.1:54321"
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)

	_ = wPipe.Close()
	os.Stderr = origStderr
	loggedBytes, _ := io.ReadAll(rPipe)
	_ = rPipe.Close()
	logged := strings.TrimSuffix(string(loggedBytes), "\n")
	if strings.ContainsAny(logged, "\r\n\u2028\u2029") {
		t.Fatalf("log should be single-line without separators: %q", logged)
	}
	if !strings.Contains(logged, `\u000a`) || !strings.Contains(logged, `\u2028`) || !strings.Contains(logged, "... reason=") {
		t.Fatalf("expected escaped separators and truncation: %q", logged)
	}
}
