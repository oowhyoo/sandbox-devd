package e2e_test

import (
	"bufio"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

var (
	buildOnce sync.Once
	builtBin  string
	buildErr  error
)

func buildDevdBinary(t *testing.T) string {
	t.Helper()
	buildOnce.Do(func() {
		tmpDir, err := os.MkdirTemp("", "devd-e2e-bin-*")
		if err != nil {
			buildErr = err
			return
		}
		ctlBin := filepath.Join(tmpDir, "devctl")
		if out, err := exec.Command("go", "build", "-o", ctlBin, "../../cmd/devctl").CombinedOutput(); err != nil {
			buildErr = err
			builtBin = string(out)
			return
		}
		builtBin = filepath.Join(tmpDir, "devd")
		cmd := exec.Command("go", "build", "-o", builtBin, "../../cmd/devd")
		if out, err := cmd.CombinedOutput(); err != nil {
			buildErr = err
			builtBin = string(out)
		}
	})
	if buildErr != nil {
		t.Fatalf("failed to build devd: %v\n%s", buildErr, builtBin)
	}
	return builtBin
}

func startDevdServer(t *testing.T, bin, cfgPath string) string {
	t.Helper()
	cmd := exec.Command(bin, "serve", "--config", cfgPath, "--listen", "127.0.0.1:0")
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatalf("stdout pipe: %v", err)
	}
	cmd.Stderr = os.Stderr
	if err := cmd.Start(); err != nil {
		t.Fatalf("start devd serve: %v", err)
	}
	t.Cleanup(func() {
		_ = cmd.Process.Kill()
		_ = cmd.Wait()
	})

	addrCh := make(chan string, 1)
	go func() {
		scanner := bufio.NewScanner(stdout)
		for scanner.Scan() {
			line := scanner.Text()
			if strings.HasPrefix(line, "LISTENING ") {
				addrCh <- strings.TrimSpace(strings.TrimPrefix(line, "LISTENING "))
				return
			}
		}
	}()

	select {
	case addr := <-addrCh:
		return "http://" + addr
	case <-time.After(5 * time.Second):
		t.Fatalf("timed out waiting for devd serve LISTENING banner")
		return ""
	}
}

func issueToken(t *testing.T, bin, cfgPath, ttl string) (string, error) {
	t.Helper()
	out, err := exec.Command(bin, "token", "issue", "--config", cfgPath, "--ttl", ttl).CombinedOutput()
	return strings.TrimSpace(string(out)), err
}

func assertUnauthorized(t *testing.T, url, authHeader string) {
	t.Helper()
	req, err := http.NewRequest(http.MethodGet, url, nil)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	if authHeader != "" {
		req.Header.Set("Authorization", authHeader)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("GET %s: %v", url, err)
	}
	defer resp.Body.Close()
	body, _ := io.ReadAll(resp.Body)
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 for auth=%q, got %d: %s", authHeader, resp.StatusCode, string(body))
	}
	var payload struct {
		OK    bool `json:"ok"`
		Error struct {
			Code string `json:"code"`
		} `json:"error"`
	}
	if err := json.Unmarshal(body, &payload); err != nil {
		t.Fatalf("invalid error JSON: %v (%s)", err, string(body))
	}
	if payload.OK || payload.Error.Code != "ERR_UNAUTHORIZED" {
		t.Fatalf("expected ok=false and ERR_UNAUTHORIZED, got: %s", string(body))
	}
}

func TestBootstrapConfigAndGuardrails(t *testing.T) {
	bin := buildDevdBinary(t)
	cfgPath := filepath.Join(t.TempDir(), "config.json")

	initCmd := exec.Command(bin, "init", "--config", cfgPath)
	if out, err := initCmd.CombinedOutput(); err != nil {
		t.Fatalf("devd init failed: %v\n%s", err, string(out))
	}

	info, err := os.Stat(cfgPath)
	if err != nil {
		t.Fatalf("config.json not created: %v", err)
	}
	if got := info.Mode().Perm(); got != 0o600 {
		t.Fatalf("expected config.json mode 0600, got %04o", got)
	}

	raw, err := os.ReadFile(cfgPath)
	if err != nil {
		t.Fatalf("read config.json: %v", err)
	}
	var doc map[string]any
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("invalid json in config.json: %v", err)
	}
	secretHex, _ := doc["hmac_secret_hex"].(string)
	if len(secretHex) != 64 {
		t.Fatalf("expected 64-char hmac_secret_hex, got len=%d (%q)", len(secretHex), secretHex)
	}
	if _, hasPlainToken := doc["token"]; hasPlainToken {
		t.Fatalf("config.json must not contain plaintext 'token' field")
	}

	if err := os.Chmod(cfgPath, 0o644); err != nil {
		t.Fatalf("chmod 0644: %v", err)
	}
	outLoose, errLoose := exec.Command(bin, "serve", "--config", cfgPath).CombinedOutput()
	if errLoose == nil || !strings.Contains(string(outLoose), "0600") {
		t.Fatalf("expected 0600 failure, got err=%v out=%s", errLoose, string(outLoose))
	}

	doc["listen"] = "0.0.0.0:19443"
	updated, _ := json.MarshalIndent(doc, "", "  ")
	if err := os.WriteFile(cfgPath, updated, 0o600); err != nil {
		t.Fatalf("write updated config: %v", err)
	}
	_ = os.Chmod(cfgPath, 0o600)
	outPub, errPub := exec.Command(bin, "serve", "--config", cfgPath).CombinedOutput()
	if errPub == nil || !strings.Contains(strings.ToLower(string(outPub)), "loopback") {
		t.Fatalf("expected loopback failure, got err=%v out=%s", errPub, string(outPub))
	}
}

func TestBootstrapTokenAuthAndHealth(t *testing.T) {
	bin := buildDevdBinary(t)
	cfgPath := filepath.Join(t.TempDir(), "config.json")
	if out, err := exec.Command(bin, "init", "--config", cfgPath).CombinedOutput(); err != nil {
		t.Fatalf("init: %v\n%s", err, string(out))
	}

	// Configure optional static_token_sha256 for known literal "bootstrap-static-secret"
	const staticLiteral = "bootstrap-static-secret"
	staticSum := sha256.Sum256([]byte(staticLiteral))
	rawCfg, _ := os.ReadFile(cfgPath)
	var cfgDoc map[string]any
	_ = json.Unmarshal(rawCfg, &cfgDoc)
	origHMAC, _ := cfgDoc["hmac_secret_hex"].(string)
	cfgDoc["static_token_sha256"] = hex.EncodeToString(staticSum[:])
	updatedCfg, _ := json.MarshalIndent(cfgDoc, "", "  ")
	_ = os.WriteFile(cfgPath, updatedCfg, 0o600)
	_ = os.Chmod(cfgPath, 0o600)

	if out, err := issueToken(t, bin, cfgPath, "169h"); err == nil {
		t.Fatalf("expected TTL > 7d to be rejected, got token: %s", out)
	}

	tok, err := issueToken(t, bin, cfgPath, "12h")
	if err != nil {
		t.Fatalf("token issue 12h failed: %v (%s)", err, tok)
	}
	parts := strings.Split(tok, ".")
	if len(parts) != 4 || parts[0] != "dvt1" {
		t.Fatalf("expected dvt1.<exp>.<nonce>.<sig> format, got %q", tok)
	}
	expUnix, err := strconv.ParseInt(parts[1], 10, 64)
	if err != nil {
		t.Fatalf("invalid exp_unix in token: %v", err)
	}

	baseURL := startDevdServer(t, bin, cfgPath)

	assertUnauthorized(t, baseURL+"/v1/health", "")
	assertUnauthorized(t, baseURL+"/v1/health", "Bearer malformed.token")
	lastChar := "a"
	if strings.HasSuffix(tok, "a") {
		lastChar = "b"
	}
	tampered := tok[:len(tok)-1] + lastChar
	assertUnauthorized(t, baseURL+"/v1/health", "Bearer "+tampered)

	shortTok, err := issueToken(t, bin, cfgPath, "1s")
	if err != nil {
		t.Fatalf("issue 1s token: %v", err)
	}
	time.Sleep(1500 * time.Millisecond)
	assertUnauthorized(t, baseURL+"/v1/health", "Bearer "+shortTok)

	for _, route := range []string{"/v1/health", "/devd/v1/health"} {
		req, _ := http.NewRequest(http.MethodGet, baseURL+route, nil)
		req.Header.Set("Authorization", "Bearer "+tok)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("GET %s: %v", route, err)
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET %s status=%d body=%s", route, resp.StatusCode, string(body))
		}
		var h struct {
			OK             bool   `json:"ok"`
			APIVersion     string `json:"api_version"`
			ServerVersion  string `json:"server_version"`
			Hostname       string `json:"hostname"`
			User           string `json:"user"`
			UID            int    `json:"uid"`
			DefaultCWD     string `json:"default_cwd"`
			TokenExpiresAt *int64 `json:"token_expires_at"`
		}
		if err := json.Unmarshal(body, &h); err != nil {
			t.Fatalf("unmarshal health: %v (%s)", err, string(body))
		}
		if !h.OK || h.APIVersion != "v1" || h.ServerVersion == "" || h.Hostname == "" || h.User == "" || h.DefaultCWD == "" {
			t.Fatalf("unexpected health payload on %s: %s", route, string(body))
		}
		if h.TokenExpiresAt == nil || *h.TokenExpiresAt != expUnix {
			t.Fatalf("expected token_expires_at=%d, got %v", expUnix, h.TokenExpiresAt)
		}
	}

	// Static token fallback returns token_expires_at: null
	staticReq, _ := http.NewRequest(http.MethodGet, baseURL+"/v1/health", nil)
	staticReq.Header.Set("Authorization", "Bearer "+staticLiteral)
	staticResp, err := http.DefaultClient.Do(staticReq)
	if err != nil {
		t.Fatalf("static GET /v1/health: %v", err)
	}
	staticBody, _ := io.ReadAll(staticResp.Body)
	staticResp.Body.Close()
	if staticResp.StatusCode != http.StatusOK || !strings.Contains(string(staticBody), `"token_expires_at":null`) {
		t.Fatalf("expected 200 with token_expires_at:null, got %d %s", staticResp.StatusCode, string(staticBody))
	}

	// devd token static issues dvk1_<64hex>, preserves hmac_secret_hex & 0600, and coexists with dvt1.*
	stOut, err := exec.Command(bin, "token", "static", "--config", cfgPath).CombinedOutput()
	if err != nil {
		t.Fatalf("token static failed: %v\n%s", err, string(stOut))
	}
	dvk := strings.TrimSpace(string(stOut))
	if !strings.HasPrefix(dvk, "dvk1_") || len(dvk) != 69 {
		t.Fatalf("expected dvk1_<64hex>, got %q", dvk)
	}
	stInfo, _ := os.Stat(cfgPath)
	rawAfterStatic, _ := os.ReadFile(cfgPath)
	var afterStatic map[string]any
	_ = json.Unmarshal(rawAfterStatic, &afterStatic)
	dvkSum := sha256.Sum256([]byte(dvk))
	if stInfo.Mode().Perm() != 0o600 || strings.Contains(string(rawAfterStatic), dvk) ||
		afterStatic["hmac_secret_hex"] != origHMAC || afterStatic["static_token_sha256"] != hex.EncodeToString(dvkSum[:]) {
		t.Fatalf("unexpected static config state: %s", string(rawAfterStatic))
	}
	for _, check := range []struct {
		bearer   string
		wantNull bool
	}{{tok, false}, {dvk, true}} {
		r, _ := http.NewRequest(http.MethodGet, baseURL+"/v1/health", nil)
		r.Header.Set("Authorization", "Bearer "+check.bearer)
		res, err := http.DefaultClient.Do(r)
		if err != nil {
			t.Fatalf("health check: %v", err)
		}
		b, _ := io.ReadAll(res.Body)
		res.Body.Close()
		if res.StatusCode != http.StatusOK || strings.Contains(string(b), `"token_expires_at":null`) != check.wantNull {
			t.Fatalf("unexpected health (%d, wantNull=%v): %s", res.StatusCode, check.wantNull, string(b))
		}
	}

	// JSON 403 ERR_PATH_OUTSIDE_ROOT echoes offending path and hint
	badPath := "/var/empty-outside-devd/file.txt"
	badReq, _ := http.NewRequest(http.MethodGet, baseURL+"/v1/artifacts?path="+url.QueryEscape(badPath), nil)
	badReq.Header.Set("Authorization", "Bearer "+dvk)
	badResp, _ := http.DefaultClient.Do(badReq)
	badBody, _ := io.ReadAll(badResp.Body)
	badResp.Body.Close()
	if badResp.StatusCode != http.StatusForbidden || !strings.Contains(string(badBody), badPath) || !strings.Contains(string(badBody), "hint:") {
		t.Fatalf("expected 403 echoing %q and hint, got %d %s", badPath, badResp.StatusCode, string(badBody))
	}

	// Rotating secret invalidates BOTH session tokens and static fallback immediately
	if out, err := exec.Command(bin, "token", "rotate", "--config", cfgPath).CombinedOutput(); err != nil {
		t.Fatalf("token rotate failed: %v\n%s", err, string(out))
	}
	assertUnauthorized(t, baseURL+"/v1/health", "Bearer "+tok)
	assertUnauthorized(t, baseURL+"/v1/health", "Bearer "+dvk)
}

func TestBootstrapClientDownloadAndDevctlStatus(t *testing.T) {
	bin := buildDevdBinary(t)
	workDir := t.TempDir()
	cfgPath := filepath.Join(workDir, "server-config.json")
	if out, err := exec.Command(bin, "init", "--config", cfgPath).CombinedOutput(); err != nil {
		t.Fatalf("init: %v\n%s", err, string(out))
	}
	tok, err := issueToken(t, bin, cfgPath, "12h")
	if err != nil {
		t.Fatalf("issue token: %v", err)
	}
	baseURL := startDevdServer(t, bin, cfgPath)

	req, _ := http.NewRequest(http.MethodGet, baseURL+"/devd/v1/client", nil)
	req.Header.Set("Authorization", "Bearer "+tok)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("GET /devd/v1/client: %v", err)
	}
	scriptBytes, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 from /devd/v1/client, got %d: %s", resp.StatusCode, string(scriptBytes))
	}
	headerSHA := resp.Header.Get("X-Content-Sha256")
	actualSum := sha256.Sum256(scriptBytes)
	actualSHA := hex.EncodeToString(actualSum[:])
	if len(headerSHA) != 64 || headerSHA != actualSHA {
		t.Fatalf("X-Content-Sha256 mismatch: header=%q actual=%q", headerSHA, actualSHA)
	}
	if !strings.HasPrefix(string(scriptBytes), "\x7fELF") {
		t.Fatalf("expected compiled ELF binary from /v1/client")
	}

	devctlPath := filepath.Join(workDir, "devctl")
	if err := os.WriteFile(devctlPath, scriptBytes, 0o700); err != nil {
		t.Fatalf("write devctl: %v", err)
	}
	clientCfgPath := filepath.Join(workDir, "client-config.json")
	clientCfgJSON, _ := json.Marshal(map[string]string{
		"base_url": baseURL + "/devd",
		"token":    tok,
	})
	if err := os.WriteFile(clientCfgPath, clientCfgJSON, 0o600); err != nil {
		t.Fatalf("write client-config.json: %v", err)
	}

	stateDir := filepath.Join(workDir, "state")
	t.Cleanup(func() {
		stopCmd := exec.Command(devctlPath, "pool-stop")
		stopCmd.Env = append(os.Environ(), "DEVCTL_CONFIG="+clientCfgPath, "DEVCTL_STATE_DIR="+stateDir)
		_ = stopCmd.Run()
	})

	runStatus := func() string {
		cmd := exec.Command(devctlPath, "status")
		cmd.Env = append(os.Environ(),
			"DEVCTL_CONFIG="+clientCfgPath,
			"DEVCTL_STATE_DIR="+stateDir,
		)
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("devctl status failed: %v\n%s", err, string(out))
		}
		return string(out)
	}

	out1 := runStatus()
	sockPath := filepath.Join(stateDir, "pool.sock")
	sockInfo1, err := os.Stat(sockPath)
	if err != nil {
		t.Fatalf("expected pool.sock at %s: %v", sockPath, err)
	}

	out2 := runStatus()
	sockInfo2, err := os.Stat(sockPath)
	if err != nil {
		t.Fatalf("expected pool.sock after second call: %v", err)
	}
	if !os.SameFile(sockInfo1, sockInfo2) {
		t.Fatalf("expected pool.sock to be reused across consecutive devctl status calls")
	}

	for _, out := range []string{out1, out2} {
		if !strings.Contains(out, "server_version=") || !strings.Contains(out, "client_version=") || !strings.Contains(out, "ttl_remaining") {
			t.Fatalf("expected devctl status output to contain server_version, client_version and ttl_remaining, got:\n%s", out)
		}
	}
}
