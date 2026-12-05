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
