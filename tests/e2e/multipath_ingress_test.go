package e2e_test

import (
	"encoding/json"
	"encoding/pem"
	"io"
	"net/http"
	"net/http/httptest"
	"net/http/httputil"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
)

func writeTLSServerCAPEM(t *testing.T, srv *httptest.Server) string {
	t.Helper()
	cert := srv.Certificate()
	pemBytes := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: cert.Raw})
	certPath := filepath.Join(t.TempDir(), "ca.pem")
	if err := os.WriteFile(certPath, pemBytes, 0o600); err != nil {
		t.Fatalf("write ca.pem: %v", err)
	}
	return certPath
}

func TestMultipathIngressHealthzAndServerAdvertisedHTTPSDiscovery(t *testing.T) {
	bin := buildDevdBinary(t)
	srvDir := t.TempDir()
	srvCfg := filepath.Join(srvDir, "server.json")
	if out, err := exec.Command(bin, "init", "--config", srvCfg).CombinedOutput(); err != nil {
		t.Fatalf("devd init: %v\n%s", err, string(out))
	}

	// 1. Server config.Validate rejects non-https ingress_urls at startup.
	rawCfg, _ := os.ReadFile(srvCfg)
	var doc map[string]any
	_ = json.Unmarshal(rawCfg, &doc)
	doc["allowed_roots"] = []string{srvDir}
	doc["ingress_urls"] = []string{"http://127.0.0.1:19999"}
	badBytes, _ := json.MarshalIndent(doc, "", "  ")
	_ = os.WriteFile(srvCfg, badBytes, 0o600)
	if out, err := exec.Command(bin, "serve", "--config", srvCfg, "--listen", "127.0.0.1:0").CombinedOutput(); err == nil {
		t.Fatalf("expected devd serve to reject http:// ingress_urls, got success: %s", string(out))
	}

	// 2. Start real TLS proxy that will forward to devd once devd starts.
	var backendURL atomic.Value
	var tlsProxyHits atomic.Int32
	tlsEdge := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		tlsProxyHits.Add(1)
		targetStr, _ := backendURL.Load().(string)
		parsed, _ := url.Parse(targetStr)
		httputil.NewSingleHostReverseProxy(parsed).ServeHTTP(w, r)
	}))
	defer tlsEdge.Close()
	caPath := writeTLSServerCAPEM(t, tlsEdge)

	// Configure devd with valid https:// Server-Advertised Ingress (tlsEdge.URL + /devd/ prefix).
	advertisedHTTPS := tlsEdge.URL + "/devd/"
	doc["ingress_urls"] = []string{advertisedHTTPS}
	goodBytes, _ := json.MarshalIndent(doc, "", "  ")
	_ = os.WriteFile(srvCfg, goodBytes, 0o600)
	_ = os.Chmod(srvCfg, 0o600)

	tok, err := issueToken(t, bin, srvCfg, "12h")
	if err != nil {
		t.Fatalf("issue token: %v", err)
	}
	auditFile := filepath.Join(t.TempDir(), "audit-healthz.jsonl")
	t.Setenv("DEVD_AUDIT_LOG", auditFile)
	liveDevdURL := startDevdServer(t, bin, srvCfg)
	backendURL.Store(liveDevdURL)

	// 3. Unauthenticated /healthz and /devd/healthz return {"ok":true}\n with zero metadata and zero audit log.
	for _, p := range []string{"/healthz", "/devd/healthz"} {
		resp, err := http.Get(liveDevdURL + p)
		if err != nil {
			t.Fatalf("GET %s: %v", p, err)
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK || string(body) != "{\"ok\":true}\n" {
			t.Fatalf("GET %s = (%d, %q), want (200, {\"ok\":true}\\n)", p, resp.StatusCode, string(body))
		}
	}
	if rawAudit, err := os.ReadFile(auditFile); err == nil && strings.TrimSpace(string(rawAudit)) != "" {
		t.Fatalf("expected zero audit records after unauth /healthz probes, got: %s", string(rawAudit))
	}

	// 4. Client starts with ONLY seedEdge in client.json (zero knowledge of tlsEdge).
	parsedDevd, _ := url.Parse(liveDevdURL)
	devdProxy := httputil.NewSingleHostReverseProxy(parsedDevd)
	var seedHealthy atomic.Bool
	seedHealthy.Store(true)
	seedEdge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !seedHealthy.Load() {
			w.WriteHeader(530)
			return
		}
		devdProxy.ServeHTTP(w, r)
	}))
	defer seedEdge.Close()

	env := setupMultiFailoverEnv(t, seedEdge.URL, nil, liveDevdURL, tok)
	env.extraEnv = []string{"SSL_CERT_FILE=" + caPath, "DEVCTL_NO_SELF_UPDATE=1"}

	// Initial status discovers advertisedHTTPS from /v1/health and writes 0600 ingress_cache.json.
	statusOut := env.mustRun(t, "status")
	if !strings.Contains(statusOut, "ok=true") {
		t.Fatalf("unexpected status output: %s", statusOut)
	}
	cacheFile := filepath.Join(env.stateDir, "ingress_cache.json")
	info, err := os.Stat(cacheFile)
	if err != nil {
		t.Fatalf("expected %s created: %v", cacheFile, err)
	}
	if runtime.GOOS != "windows" && info.Mode().Perm() != 0o600 {
		t.Fatalf("ingress_cache.json perm = %04o, want 0600", info.Mode().Perm())
	}
	rawCache, _ := os.ReadFile(cacheFile)
	wantNorm := strings.TrimRight(advertisedHTTPS, "/")
	if !strings.Contains(string(rawCache), wantNorm) {
		t.Fatalf("ingress_cache.json = %s, want %s", string(rawCache), wantNorm)
	}

	// 5. Seed edge stalls with HTTP 530 -> devctl routes automatically via discovered HTTPS advertised ingress!
	seedHealthy.Store(false)
	code, stdOut, stdErr := env.runSplit("--cwd", srvDir, "--", "echo", "via-advertised-https")
	if code != 0 || stdOut != "via-advertised-https\n" || stdErr != "" {
		t.Fatalf("run over advertised ingress: code=%d stdout=%q stderr=%q", code, stdOut, stdErr)
	}
	if tlsProxyHits.Load() == 0 {
		t.Fatal("expected traffic routed over Server-Advertised HTTPS ingress")
	}

	// 6. Local seed URL is never deleted from Ingress Pool.
	routesOut := env.mustRun(t, "status", "--routes")
	if !strings.Contains(routesOut, seedEdge.URL) || !strings.Contains(routesOut, wantNorm) {
		t.Fatalf("expected both seed and advertised routes preserved in status --routes:\n%s", routesOut)
	}
}
