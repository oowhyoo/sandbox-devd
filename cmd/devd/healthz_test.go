package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"devd/internal/audit"
	"devd/internal/auth"
	"devd/internal/clientembed"
	"devd/internal/config"
	"devd/internal/jobs"
	"devd/internal/pathguard"
)

func TestHealthzUnauthenticatedZeroAuditAndHealthAdvertisesIngress(t *testing.T) {
	tmp := t.TempDir()
	cfgPath := filepath.Join(tmp, "config.json")
	cfg, err := config.Init(cfgPath)
	if err != nil {
		t.Fatalf("config.Init: %v", err)
	}
	cfg.AllowedRoots = []string{tmp}
	cfg.IngressURLs = []string{"https://funnel.example.ts.net/devd", "https://cdn.example.com:2053"}
	if err := config.Save(cfgPath, cfg); err != nil {
		t.Fatalf("config.Save: %v", err)
	}

	guard, err := pathguard.New("", cfg.AllowedRoots)
	if err != nil {
		t.Fatalf("pathguard.New: %v", err)
	}
	jobMgr, err := jobs.NewManager(guard)
	if err != nil {
		t.Fatalf("jobs.NewManager: %v", err)
	}
	verifier, err := auth.NewDynamicVerifier(cfgPath, false)
	if err != nil {
		t.Fatalf("auth.NewDynamicVerifier: %v", err)
	}
	auditPath := filepath.Join(tmp, "audit.jsonl")
	rec := audit.NewRecorder(auditPath, clientembed.ServerVersion)
	mux, err := buildMux(guard, jobMgr, cfg.IngressURLs)
	if err != nil {
		t.Fatalf("buildMux: %v", err)
	}
	handler := buildHTTPHandler(mux, verifier, rec)

	// 1. Unauthenticated /healthz and /devd/healthz return {"ok":true}\n with zero metadata and zero audit log.
	for _, path := range []string{"/healthz", "/devd/healthz"} {
		w := httptest.NewRecorder()
		req := httptest.NewRequest(http.MethodGet, path, nil)
		handler.ServeHTTP(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("GET %s status = %d, want 200", path, w.Code)
		}
		if ct := w.Header().Get("Content-Type"); ct != "application/json; charset=utf-8" {
			t.Errorf("GET %s Content-Type = %q, want application/json; charset=utf-8", path, ct)
		}
		if body := w.Body.String(); body != "{\"ok\":true}\n" {
			t.Fatalf("GET %s body = %q, want %q", path, body, "{\"ok\":true}\n")
		}
	}
	if rawAudit, err := os.ReadFile(auditPath); err == nil && strings.TrimSpace(string(rawAudit)) != "" {
		t.Fatalf("expected zero audit records for /healthz, got: %s", string(rawAudit))
	}

	// 2. Unauthenticated /v1/health still requires auth.
	wUnauth := httptest.NewRecorder()
	handler.ServeHTTP(wUnauth, httptest.NewRequest(http.MethodGet, "/v1/health", nil))
	if wUnauth.Code != http.StatusUnauthorized {
		t.Fatalf("unauth GET /v1/health status = %d, want 401", wUnauth.Code)
	}

	// 3. Authenticated /v1/health returns ingress_urls.
	tok, err := auth.IssueToken(cfg.HMACSecretHex, time.Hour, time.Now())
	if err != nil {
		t.Fatalf("IssueToken: %v", err)
	}
	wAuth := httptest.NewRecorder()
	reqAuth := httptest.NewRequest(http.MethodGet, "/devd/v1/health", nil)
	reqAuth.Header.Set("Authorization", "Bearer "+tok)
	handler.ServeHTTP(wAuth, reqAuth)
	if wAuth.Code != http.StatusOK {
		t.Fatalf("authed GET /devd/v1/health status = %d, want 200", wAuth.Code)
	}
	var hresp clientembed.HealthResponse
	if err := json.Unmarshal(wAuth.Body.Bytes(), &hresp); err != nil {
		t.Fatalf("decode HealthResponse: %v", err)
	}
	if !slices.Equal(hresp.IngressURLs, cfg.IngressURLs) {
		t.Fatalf("HealthResponse.IngressURLs = %v, want %v", hresp.IngressURLs, cfg.IngressURLs)
	}
}
