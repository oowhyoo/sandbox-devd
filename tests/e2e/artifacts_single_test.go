package e2e_test

import (
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

type artifactEnv struct {
	t         *testing.T
	homeDir   string
	baseURL   string
	token     string
	devctl    string
	clientEnv []string
}

func setupArtifactEnv(t *testing.T) *artifactEnv {
	t.Helper()
	bin := buildDevdBinary(t)
	metaDir := t.TempDir()
	homeDir := t.TempDir()
	cfgPath := filepath.Join(metaDir, "config.json")
	if out, err := exec.Command(bin, "init", "--config", cfgPath).CombinedOutput(); err != nil {
		t.Fatalf("init: %v\n%s", err, string(out))
	}
	rawCfg, _ := os.ReadFile(cfgPath)
	var doc map[string]any
	_ = json.Unmarshal(rawCfg, &doc)
	doc["allowed_roots"] = []string{homeDir}
	updated, _ := json.MarshalIndent(doc, "", "  ")
	_ = os.WriteFile(cfgPath, updated, 0o600)
	_ = os.Chmod(cfgPath, 0o600)

	tok, err := issueToken(t, bin, cfgPath, "1h")
	if err != nil {
		t.Fatalf("issue token: %v", err)
	}

	srvCmd := exec.Command(bin, "serve", "--config", cfgPath, "--listen", "127.0.0.1:0")
	srvCmd.Env = append(os.Environ(), "HOME="+homeDir)
	stdoutPipe, err := srvCmd.StdoutPipe()
	if err != nil {
		t.Fatalf("stdout pipe: %v", err)
	}
	srvCmd.Stderr = os.Stderr
	if err := srvCmd.Start(); err != nil {
		t.Fatalf("start serve: %v", err)
	}
	t.Cleanup(func() {
		_ = srvCmd.Process.Kill()
		_ = srvCmd.Wait()
	})
	var lineBuf [256]byte
	n, _ := stdoutPipe.Read(lineBuf[:])
	banner := strings.TrimSpace(string(lineBuf[:n]))
	baseURL := "http://" + strings.TrimSpace(strings.TrimPrefix(strings.Split(banner, "\n")[0], "LISTENING "))

	req, _ := http.NewRequest(http.MethodGet, baseURL+"/v1/client", nil)
	req.Header.Set("Authorization", "Bearer "+tok)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("fetch client: %v", err)
	}
	script, _ := io.ReadAll(resp.Body)
	resp.Body.Close()

	devctlPath := filepath.Join(metaDir, "devctl")
	_ = os.WriteFile(devctlPath, script, 0o700)
	clientCfgPath := filepath.Join(metaDir, "client.json")
	cjson, _ := json.Marshal(map[string]string{"base_url": baseURL + "/devd", "token": tok})
	_ = os.WriteFile(clientCfgPath, cjson, 0o600)
	stateDir := filepath.Join(metaDir, "state")
	cEnv := append(os.Environ(), "DEVCTL_CONFIG="+clientCfgPath, "DEVCTL_STATE_DIR="+stateDir)
	t.Cleanup(func() {
		stopCmd := exec.Command(devctlPath, "pool-stop")
		stopCmd.Env = cEnv
		_ = stopCmd.Run()
	})
	return &artifactEnv{t: t, homeDir: homeDir, baseURL: baseURL, token: tok, devctl: devctlPath, clientEnv: cEnv}
}

func (e *artifactEnv) execDevctl(args ...string) (string, string, int) {
	e.t.Helper()
	cmd := exec.Command(e.devctl, args...)
	cmd.Env = e.clientEnv
	var outBuf, errBuf bytes.Buffer
	cmd.Stdout = &outBuf
	cmd.Stderr = &errBuf
	err := cmd.Run()
	code := 0
	if err != nil {
		var exitErr *exec.ExitError
		if errors.As(err, &exitErr) {
			code = exitErr.ExitCode()
		} else {
			e.t.Fatalf("run devctl: %v", err)
		}
	}
	return outBuf.String(), errBuf.String(), code
}

func TestSingleFileArtifactsSecurityAndAtomicity(t *testing.T) {
	env := setupArtifactEnv(t)
	outsideDir := t.TempDir()
	outsideFile := filepath.Join(outsideDir, "outside.txt")
	_ = os.WriteFile(outsideFile, []byte("outside"), 0o600)
	escapeLink := filepath.Join(env.homeDir, "escape_symlink")
	_ = os.Symlink(outsideDir, escapeLink)

	emptySum := sha256.Sum256(nil)
	emptyHex := hex.EncodeToString(emptySum[:])

	// 1. Path escape & symlink escape -> 403 ERR_PATH_OUTSIDE_ROOT
	for _, badPath := range []string{"~/../../etc/passwd", "/etc/passwd", filepath.Join(escapeLink, "outside.txt")} {
		for _, method := range []string{http.MethodGet, http.MethodPut} {
			u := env.baseURL + "/v1/artifacts?path=" + url.QueryEscape(badPath)
			req, _ := http.NewRequest(method, u, nil)
			req.Header.Set("Authorization", "Bearer "+env.token)
			if method == http.MethodPut {
				req.Header.Set("X-Content-Sha256", emptyHex)
			}
			resp, err := http.DefaultClient.Do(req)
			if err != nil {
				t.Fatalf("%s %s: %v", method, badPath, err)
			}
			body, _ := io.ReadAll(resp.Body)
			resp.Body.Close()
			if resp.StatusCode != http.StatusForbidden || !strings.Contains(string(body), "ERR_PATH_OUTSIDE_ROOT") {
				t.Fatalf("%s %s: want 403 ERR_PATH_OUTSIDE_ROOT, got %d %s", method, badPath, resp.StatusCode, string(body))
			}
		}
	}

	// 2. Protected paths -> 403 ERR_PROTECTED_PATH
	for _, prot := range []struct {
		method string
		path   string
	}{
		{http.MethodGet, "~/.config/devd/config.json"},
		{http.MethodPut, "~/.config/devd/config.json"},
		{http.MethodPut, "~/.local/bin/devd"},
		{http.MethodPut, "~/.config/systemd/user/devd.service"},
	} {
		u := env.baseURL + "/v1/artifacts?path=" + url.QueryEscape(prot.path)
		req, _ := http.NewRequest(prot.method, u, nil)
		req.Header.Set("Authorization", "Bearer "+env.token)
		req.Header.Set("X-Content-Sha256", emptyHex)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("%s %s: %v", prot.method, prot.path, err)
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusForbidden || !strings.Contains(string(body), "ERR_PROTECTED_PATH") {
			t.Fatalf("%s %s: want 403 ERR_PROTECTED_PATH, got %d %s", prot.method, prot.path, resp.StatusCode, string(body))
		}
	}

	// 3. Multi-MB full-byte-range (0x00..0xFF) binary push & pull with mode 0750
	clientDir := t.TempDir()
	srcBin := filepath.Join(clientDir, "payload.bin")
	blob := make([]byte, 2*1024*1024+257)
	for i := 0; i < 256; i++ {
		blob[i] = byte(i)
	}
	_, _ = rand.Read(blob[256:])
	if err := os.WriteFile(srcBin, blob, 0o644); err != nil {
		t.Fatalf("write srcBin: %v", err)
	}
	wantSum := sha256.Sum256(blob)

	_, stderr, code := env.execDevctl("push", srcBin, "~/nested/bin/payload.bin", "--mode", "0750")
	if code != 0 {
		t.Fatalf("devctl push failed (%d): %s", code, stderr)
	}
	remoteFile := filepath.Join(env.homeDir, "nested", "bin", "payload.bin")
	rInfo, err := os.Stat(remoteFile)
	if err != nil {
		t.Fatalf("stat remote file: %v", err)
	}
	if rInfo.Mode().Perm() != 0o750 {
		t.Fatalf("expected remote mode 0750, got %04o", rInfo.Mode().Perm())
	}
	rBytes, _ := os.ReadFile(remoteFile)
	if sha256.Sum256(rBytes) != wantSum {
		t.Fatalf("remote file sha256 mismatch")
	}

	dstBin := filepath.Join(clientDir, "pulled", "payload.bin")
	_, stderr, code = env.execDevctl("pull", "~/nested/bin/payload.bin", dstBin)
	if code != 0 {
		t.Fatalf("devctl pull failed (%d): %s", code, stderr)
	}
	pBytes, err := os.ReadFile(dstBin)
	if err != nil || sha256.Sum256(pBytes) != wantSum {
		t.Fatalf("pulled file sha256 mismatch (err=%v)", err)
	}

	// 4. Checksum mismatch leaves existing target intact and zero .devd-tmp-* leftovers
	badReq, _ := http.NewRequest(
		http.MethodPut,
		env.baseURL+"/v1/artifacts?path="+url.QueryEscape("~/nested/bin/payload.bin")+"&mode=0600",
		bytes.NewReader([]byte("corrupted-attempt")),
	)
	badReq.Header.Set("Authorization", "Bearer "+env.token)
	badReq.Header.Set("X-Content-Sha256", strings.Repeat("0", 64))
	badResp, err := http.DefaultClient.Do(badReq)
	if err != nil {
		t.Fatalf("bad PUT: %v", err)
	}
	badBody, _ := io.ReadAll(badResp.Body)
	badResp.Body.Close()
	if badResp.StatusCode != http.StatusUnprocessableEntity || !strings.Contains(string(badBody), "ERR_CHECKSUM_MISMATCH") {
		t.Fatalf("expected 422 ERR_CHECKSUM_MISMATCH, got %d %s", badResp.StatusCode, string(badBody))
	}
	afterInfo, _ := os.Stat(remoteFile)
	afterBytes, _ := os.ReadFile(remoteFile)
	if afterInfo.Mode().Perm() != 0o750 || sha256.Sum256(afterBytes) != wantSum {
		t.Fatalf("existing remote file was corrupted after failed checksum upload")
	}
	entries, _ := os.ReadDir(filepath.Dir(remoteFile))
	for _, ent := range entries {
		if strings.HasPrefix(ent.Name(), ".devd-tmp-") {
			t.Fatalf("leftover temp file found: %s", ent.Name())
		}
	}

	// 5. Pull non-existent path fails and leaves no local file
	missingLocal := filepath.Join(clientDir, "should-not-exist.bin")
	_, _, code = env.execDevctl("pull", "~/does-not-exist.bin", missingLocal)
	if code == 0 {
		t.Fatalf("expected devctl pull on missing remote path to fail")
	}
	if _, err := os.Stat(missingLocal); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("expected no partial local file at %s", missingLocal)
	}
}
