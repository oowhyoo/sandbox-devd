package e2e_test

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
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

func setupFailoverEnv(t *testing.T, primaryURL, fallbackURL, tok string) failoverEnv {
	t.Helper()
	workDir := t.TempDir()
	req, _ := http.NewRequest(http.MethodGet, fallbackURL+"/v1/client", nil)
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
		"fallback_urls":         []string{fallbackURL},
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

func (e failoverEnv) runIgnoringErr(args ...string) string {
	cmd := exec.Command(e.devctlPath, args...)
	cmd.Env = append(os.Environ(), "DEVCTL_CONFIG="+e.cfgPath, "DEVCTL_STATE_DIR="+e.stateDir)
	out, _ := cmd.CombinedOutput()
	return string(out)
}

func (e failoverEnv) mustRun(t *testing.T, args ...string) string {
	t.Helper()
	cmd := exec.Command(e.devctlPath, args...)
	cmd.Env = append(os.Environ(), "DEVCTL_CONFIG="+e.cfgPath, "DEVCTL_STATE_DIR="+e.stateDir)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("devctl %v failed: %v\n%s", args, err, string(out))
	}
	return string(out)
}

func TestFailoverStickyCooldownAndRecovery(t *testing.T) {
	bin := buildDevdBinary(t)
	srvDir := t.TempDir()
	fallbackURL, tok := initServerWithRoot(t, bin, srvDir)

	var primaryHealthy atomic.Bool
	var primaryHits atomic.Int32
	primarySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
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

	env := setupFailoverEnv(t, primarySrv.URL, fallbackURL, tok)

	statusOut := env.mustRun(t, "status")
	if !strings.Contains(statusOut, "endpoint="+fallbackURL) {
		t.Fatalf("expected fallback endpoint in status, got: %s", statusOut)
	}
	hitsAfterFirst := primaryHits.Load()
	if hitsAfterFirst == 0 {
		t.Fatalf("expected primary to be probed initially")
	}

	execOut := env.mustRun(t, "exec", "--cwd", srvDir, "--", "echo", "via-fallback")
	if strings.TrimSpace(execOut) != "via-fallback" {
		t.Fatalf("unexpected exec output: %q", execOut)
	}
	if got := primaryHits.Load(); got != hitsAfterFirst {
		t.Fatalf("expected sticky cooldown to skip primary (hits=%d, want %d)", got, hitsAfterFirst)
	}

	srcFile := filepath.Join(env.workDir, "sample.txt")
	_ = os.WriteFile(srcFile, []byte("failover-artifact-payload"), 0o644)
	remoteTarget := filepath.Join(srvDir, "uploaded.txt")
	env.mustRun(t, "push", srcFile, remoteTarget)
	pulledFile := filepath.Join(env.workDir, "pulled.txt")
	env.mustRun(t, "pull", remoteTarget, pulledFile)

	primaryHealthy.Store(true)
	time.Sleep(1200 * time.Millisecond)
	recoveredOut := env.mustRun(t, "status")
	if !strings.Contains(recoveredOut, "0.1.0-primary") || !strings.Contains(recoveredOut, "endpoint="+primarySrv.URL) {
		t.Fatalf("expected recovery to primary endpoint, got: %s", recoveredOut)
	}
}

func TestFailoverDoesNotMaskAuthErrors(t *testing.T) {
	bin := buildDevdBinary(t)
	fallbackURL, tok := initServerWithRoot(t, bin, t.TempDir())

	authRejectPrimary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = w.Write([]byte(`{"ok":false,"error":{"code":"ERR_UNAUTHORIZED","message":"expired"}}`))
	}))
	defer authRejectPrimary.Close()

	env := setupFailoverEnv(t, authRejectPrimary.URL, fallbackURL, tok)
	out := env.runIgnoringErr("status")
	if !strings.Contains(out, "HTTP 401") {
		t.Fatalf("expected 401 auth error without failing over to fallback, got: %s", out)
	}
}
