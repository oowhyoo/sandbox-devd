package e2e_test

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"net/http/httputil"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

type failoverEnv struct {
	devctlPath string
	cfgPath    string
	stateDir   string
	workDir    string
	extraEnv   []string
}

func initServerWithRoot(t *testing.T, bin, srvDir string) (string, string) {
	t.Helper()
	srvCfg := filepath.Join(srvDir, "server.json")
	if out, err := exec.Command(bin, "init", "--config", srvCfg).CombinedOutput(); err != nil {
		t.Fatalf("init: %v\n%s", err, string(out))
	}
	rawCfg, _ := os.ReadFile(srvCfg)
	var doc map[string]any
	_ = json.Unmarshal(rawCfg, &doc)
	doc["allowed_roots"] = []string{srvDir}
	updated, _ := json.MarshalIndent(doc, "", "  ")
	_ = os.WriteFile(srvCfg, updated, 0o600)
	_ = os.Chmod(srvCfg, 0o600)
	tok, err := issueToken(t, bin, srvCfg, "12h")
	if err != nil {
		t.Fatalf("issue token: %v", err)
	}
	return startDevdServer(t, bin, srvCfg), tok
}

func setupMultiFailoverEnv(t *testing.T, primaryURL string, fallbackURLs []string, downloadFrom, tok string) failoverEnv {
	t.Helper()
	workDir := t.TempDir()
	req, _ := http.NewRequest(http.MethodGet, downloadFrom+"/v1/client", nil)
	req.Header.Set("Authorization", "Bearer "+tok)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("download devctl client: %v", err)
	}
	scriptBytes, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	devctlPath := filepath.Join(workDir, "devctl")
	if err := os.WriteFile(devctlPath, scriptBytes, 0o700); err != nil {
		t.Fatalf("write devctl: %v", err)
	}
	cfgPath := filepath.Join(workDir, "client.json")
	rawCfg, _ := json.Marshal(map[string]any{
		"base_url":              primaryURL,
		"fallback_urls":         fallbackURLs,
		"token":                 tok,
		"failover_cooldown_sec": 1.0,
	})
	if err := os.WriteFile(cfgPath, rawCfg, 0o600); err != nil {
		t.Fatalf("write client.json: %v", err)
	}
	env := failoverEnv{
		devctlPath: devctlPath,
		cfgPath:    cfgPath,
		stateDir:   filepath.Join(workDir, "state"),
		workDir:    workDir,
	}
	t.Cleanup(func() {
		_ = env.runIgnoringErr("pool-stop")
	})
	return env
}

func setupFailoverEnv(t *testing.T, primaryURL, fallbackURL, tok string) failoverEnv {
	t.Helper()
	return setupMultiFailoverEnv(t, primaryURL, []string{fallbackURL}, fallbackURL, tok)
}

func (e failoverEnv) buildEnv() []string {
	base := append(os.Environ(), "DEVCTL_CONFIG="+e.cfgPath, "DEVCTL_STATE_DIR="+e.stateDir)
	return append(base, e.extraEnv...)
}

func (e failoverEnv) runSplit(args ...string) (int, string, string) {
	cmd := exec.Command(e.devctlPath, args...)
	cmd.Env = e.buildEnv()
	var outBuf, errBuf bytes.Buffer
	cmd.Stdout = &outBuf
	cmd.Stderr = &errBuf
	err := cmd.Run()
	code := 0
	if err != nil {
		code = 1
		if ee, ok := err.(*exec.ExitError); ok {
			code = ee.ExitCode()
		}
	}
	return code, outBuf.String(), errBuf.String()
}

func (e failoverEnv) runIgnoringErr(args ...string) string {
	cmd := exec.Command(e.devctlPath, args...)
	cmd.Env = e.buildEnv()
	out, _ := cmd.CombinedOutput()
	return string(out)
}

func (e failoverEnv) mustRun(t *testing.T, args ...string) string {
	t.Helper()
	cmd := exec.Command(e.devctlPath, args...)
	cmd.Env = e.buildEnv()
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("devctl %v failed: %v\n%s", args, err, string(out))
	}
	return string(out)
}

func newStatusStubServer(status int, body string) (*httptest.Server, *atomic.Int32) {
	var hits atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		_, _ = io.Copy(io.Discard, r.Body)
		w.WriteHeader(status)
		_, _ = w.Write([]byte(body))
	}))
	return srv, &hits
}

func newHeaderInspectingProxy(t *testing.T, targetURL string) (*httptest.Server, *atomic.Int32, *atomic.Int32) {
	t.Helper()
	parsed, err := url.Parse(targetURL)
	if err != nil {
		t.Fatalf("parse target url: %v", err)
	}
	proxy := httputil.NewSingleHostReverseProxy(parsed)
	var hits, leaked atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		for k := range r.Header {
			lk := strings.ToLower(k)
			if strings.HasPrefix(lk, "x-devctl-") && lk != "x-devctl-meta" && lk != "x-devctl-req-id" && lk != "x-devctl-telemetry" {
				leaked.Add(1)
			}
		}
		proxy.ServeHTTP(w, r)
	}))
	return srv, &hits, &leaked
}

func TestFailoverStickyCooldownAndRecovery(t *testing.T) {
	bin := buildDevdBinary(t)
	srvDir := t.TempDir()
	liveOriginURL, tok := initServerWithRoot(t, bin, srvDir)

	var primaryHealthy atomic.Bool
	var primaryHits atomic.Int32
	primarySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/healthz" {
			if !primaryHealthy.Load() {
				w.WriteHeader(522)
				return
			}
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte("{\"ok\":true}\n"))
			return
		}
		primaryHits.Add(1)
		if !primaryHealthy.Load() {
			w.WriteHeader(522)
			_, _ = w.Write([]byte("origin connection timed out"))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"ok":true,"api_version":"v1","server_version":"0.1.0-primary","hostname":"pri","user":"u","uid":1000,"default_cwd":"/tmp","token_expires_at":1999999999}`))
	}))
	defer primarySrv.Close()

	parsedOrigin, _ := url.Parse(liveOriginURL)
	originProxy := httputil.NewSingleHostReverseProxy(parsedOrigin)
	var fallbackHealthy atomic.Bool
	fallbackHealthy.Store(true)
	fallbackEdge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !fallbackHealthy.Load() {
			w.WriteHeader(530)
			return
		}
		originProxy.ServeHTTP(w, r)
	}))
	defer fallbackEdge.Close()

	env := setupMultiFailoverEnv(t, primarySrv.URL, []string{fallbackEdge.URL}, liveOriginURL, tok)
	env.extraEnv = []string{"DEVCTL_BREAKER_BASE_MS=250"}

	statusOut := env.mustRun(t, "status")
	if !strings.Contains(statusOut, "endpoint="+fallbackEdge.URL) {
		t.Fatalf("expected fallback endpoint in status, got: %s", statusOut)
	}
	hitsAfterFirst := primaryHits.Load()
	if hitsAfterFirst == 0 {
		t.Fatalf("expected primary to be tried initially")
	}

	execOut := env.mustRun(t, "--cwd", srvDir, "--", "echo", "via-fallback")
	if strings.TrimSpace(execOut) != "via-fallback" {
		t.Fatalf("unexpected exec output: %q", execOut)
	}
	if got := primaryHits.Load(); got != hitsAfterFirst {
		t.Fatalf("expected sticky Route Scorer to skip degraded primary (hits=%d, want %d)", got, hitsAfterFirst)
	}

	srcFile := filepath.Join(env.workDir, "sample.txt")
	_ = os.WriteFile(srcFile, []byte("failover-artifact-payload"), 0o644)
	remoteTarget := filepath.Join(srvDir, "uploaded.txt")
	env.mustRun(t, "push", srcFile, remoteTarget)
	pulledFile := filepath.Join(env.workDir, "pulled.txt")
	env.mustRun(t, "pull", remoteTarget, pulledFile)

	// ADR-006: failover_cooldown_sec=1.0 is parsed without error, and active healthy fallback
	// MUST NOT blindly snap back to base_url merely because 1.2s elapsed.
	primaryHealthy.Store(true)
	time.Sleep(1200 * time.Millisecond)
	stickyOut := env.mustRun(t, "status")
	if !strings.Contains(stickyOut, "endpoint="+fallbackEdge.URL) {
		t.Fatalf("expected zero blind snap-back while fallback remains healthy, got: %s", stickyOut)
	}

	// Once fallback edge degrades (530), Route Scorer switches back to recovered primary.
	fallbackHealthy.Store(false)
	recoveredOut := env.mustRun(t, "status")
	if !strings.Contains(recoveredOut, "0.1.0-primary") || !strings.Contains(recoveredOut, "endpoint="+primarySrv.URL) {
		t.Fatalf("expected recovery to primary endpoint when fallback degrades, got: %s", recoveredOut)
	}
}

func TestFailoverDoesNotMaskAuthErrors(t *testing.T) {
	bin := buildDevdBinary(t)
	fallbackURL, tok := initServerWithRoot(t, bin, t.TempDir())

	authRejectPrimary, _ := newStatusStubServer(http.StatusUnauthorized, `{"ok":false,"error":{"code":"ERR_UNAUTHORIZED","message":"expired"}}`)
	defer authRejectPrimary.Close()

	env := setupFailoverEnv(t, authRejectPrimary.URL, fallbackURL, tok)
	out := env.runIgnoringErr("status")
	if !strings.Contains(out, "HTTP 401") {
		t.Fatalf("expected 401 auth error without failing over to fallback, got: %s", out)
	}
}

func TestReplayableStreamPushFailoverAcrossThreeEndpoints(t *testing.T) {
	bin := buildDevdBinary(t)
	srvDir := t.TempDir()
	liveURL, tok := initServerWithRoot(t, bin, srvDir)

	dead1, dead1Hits := newStatusStubServer(522, "origin timed out")
	defer dead1.Close()
	dead2, dead2Hits := newStatusStubServer(530, "origin unreachable")
	defer dead2.Close()
	liveProxy, liveHits, leakedHdrs := newHeaderInspectingProxy(t, liveURL)
	defer liveProxy.Close()

	env := setupMultiFailoverEnv(t, dead1.URL, []string{dead2.URL, liveProxy.URL}, liveURL, tok)

	// 1. Single push of a >64 KiB compressible file across [dead1, dead2, live3]
	largePayload := []byte(strings.Repeat("replayable-failover-compressible-line-0123456789\n", 1800))
	localFile := filepath.Join(env.workDir, "large.txt")
	_ = os.WriteFile(localFile, largePayload, 0o644)
	remoteFile := filepath.Join(srvDir, "large-remote.txt")
	env.mustRun(t, "push", localFile, remoteFile)

	gotFile, err := os.ReadFile(remoteFile)
	if err != nil || !bytes.Equal(gotFile, largePayload) {
		t.Fatalf("remote file mismatch after 3-endpoint failover: err=%v len=%d want=%d", err, len(gotFile), len(largePayload))
	}
	if dead1Hits.Load() == 0 || dead2Hits.Load() == 0 || liveHits.Load() == 0 {
		t.Fatalf("expected all 3 endpoints visited (dead1=%d dead2=%d live3=%d)", dead1Hits.Load(), dead2Hits.Load(), liveHits.Load())
	}

	// 2. Fresh daemon stateDir pushes a directory across [dead1, dead2, live3]
	dirEnv := env
	dirEnv.stateDir = filepath.Join(env.workDir, "state-dir-push")
	t.Cleanup(func() { _ = dirEnv.runIgnoringErr("pool-stop") })
	d1Before, d2Before := dead1Hits.Load(), dead2Hits.Load()

	localDir := filepath.Join(env.workDir, "dir-src")
	_ = os.MkdirAll(filepath.Join(localDir, "nested"), 0o755)
	_ = os.WriteFile(filepath.Join(localDir, "nested", "big.txt"), largePayload, 0o644)
	remoteDir := filepath.Join(srvDir, "dir-dst")
	dirEnv.mustRun(t, "push", localDir, remoteDir)

	gotDirFile, err := os.ReadFile(filepath.Join(remoteDir, "nested", "big.txt"))
	if err != nil || !bytes.Equal(gotDirFile, largePayload) {
		t.Fatalf("remote dir file mismatch after 3-endpoint failover: err=%v", err)
	}
	if dead1Hits.Load() <= d1Before || dead2Hits.Load() <= d2Before {
		t.Fatalf("expected directory push to traverse dead1 & dead2 before live3")
	}
	if leakedHdrs.Load() != 0 {
		t.Fatalf("expected zero X-Devctl-* headers forwarded upstream, got %d", leakedHdrs.Load())
	}
}

func TestReplayablePushDoesNotMaskAuthErrors(t *testing.T) {
	bin := buildDevdBinary(t)
	srvDir := t.TempDir()
	liveURL, tok := initServerWithRoot(t, bin, srvDir)

	for _, code := range []int{http.StatusUnauthorized, http.StatusForbidden} {
		authSrv, _ := newStatusStubServer(code, `{"ok":false,"error":{"code":"ERR_AUTH","message":"denied"}}`)
		liveProxy, liveHits, _ := newHeaderInspectingProxy(t, liveURL)

		env := setupMultiFailoverEnv(t, authSrv.URL, []string{liveProxy.URL}, liveURL, tok)
		localFile := filepath.Join(env.workDir, "payload.txt")
		_ = os.WriteFile(localFile, []byte(strings.Repeat("auth-check-data\n", 5000)), 0o644)

		out := env.runIgnoringErr("push", localFile, filepath.Join(srvDir, "blocked.txt"))
		authSrv.Close()
		liveProxy.Close()

		wantCode := http.StatusText(code)
		if !strings.Contains(out, "HTTP 401") && !strings.Contains(out, "HTTP 403") {
			t.Fatalf("expected %s error without failover, got: %s", wantCode, out)
		}
		if liveHits.Load() != 0 {
			t.Fatalf("expected fallback never hit on HTTP %d, got %d hits", code, liveHits.Load())
		}
	}
}

func filterEnvWithout(keys ...string) []string {
	drop := make(map[string]bool, len(keys))
	for _, k := range keys {
		drop[k] = true
	}
	out := make([]string, 0, len(os.Environ()))
	for _, kv := range os.Environ() {
		k, _, _ := strings.Cut(kv, "=")
		if !drop[k] {
			out = append(out, kv)
		}
	}
	return out
}

func TestDefaultTempDirSocketIsolationAcrossSharedHome(t *testing.T) {
	bin := buildDevdBinary(t)
	urlA, tokA := initServerWithRoot(t, bin, t.TempDir())
	urlB, tokB := initServerWithRoot(t, bin, t.TempDir())

	baseEnv := setupFailoverEnv(t, urlA, urlA, tokA)
	sharedHome := t.TempDir()
	tmpDir := filepath.Join(t.TempDir(), "s")
	_ = os.MkdirAll(tmpDir, 0o700)

	cfgA := filepath.Join(sharedHome, "cfg-a.json")
	cfgB := filepath.Join(sharedHome, "cfg-b.json")
	rawA, _ := json.Marshal(map[string]any{"base_url": urlA, "token": tokA})
	rawB, _ := json.Marshal(map[string]any{"base_url": urlB, "token": tokB})
	_ = os.WriteFile(cfgA, rawA, 0o600)
	_ = os.WriteFile(cfgB, rawB, 0o600)

	runWithCfg := func(cfg string, args ...string) string {
		cmd := exec.Command(baseEnv.devctlPath, args...)
		cmd.Env = append(filterEnvWithout("DEVCTL_STATE_DIR", "DEVCTL_CONFIG", "HOME", "TMPDIR"),
			"HOME="+sharedHome, "TMPDIR="+tmpDir, "DEVCTL_CONFIG="+cfg)
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("devctl (%s) %v failed: %v\n%s", cfg, args, err, string(out))
		}
		return string(out)
	}
	t.Cleanup(func() {
		for _, c := range []string{cfgA, cfgB} {
			cmd := exec.Command(baseEnv.devctlPath, "pool-stop")
			cmd.Env = append(filterEnvWithout("DEVCTL_STATE_DIR", "DEVCTL_CONFIG", "HOME", "TMPDIR"),
				"HOME="+sharedHome, "TMPDIR="+tmpDir, "DEVCTL_CONFIG="+c)
			_, _ = cmd.CombinedOutput()
		}
	})

	outA := runWithCfg(cfgA, "status")
	outB := runWithCfg(cfgB, "status")
	if !strings.Contains(outA, "endpoint="+urlA) || !strings.Contains(outB, "endpoint="+urlB) {
		t.Fatalf("expected isolated daemons per config, got A=%q B=%q", outA, outB)
	}

	if _, err := os.Stat(filepath.Join(sharedHome, ".cache", "devctl", "pool.sock")); !os.IsNotExist(err) {
		t.Fatalf("expected no pool.sock in shared $HOME/.cache/devctl when DEVCTL_STATE_DIR is unset")
	}
	socks, _ := filepath.Glob(filepath.Join(tmpDir, "devctl-*.sock"))
	if len(socks) != 2 {
		t.Fatalf("expected 2 isolated temp sockets in TMPDIR, found %v", socks)
	}
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if _, err := os.Stat(filepath.Join(sharedHome, ".cache", "devctl", "remote_home.txt")); err == nil {
			return
		}
		time.Sleep(40 * time.Millisecond)
	}
	t.Fatalf("expected remote_home.txt persisted under shared $HOME/.cache/devctl")
}
