package e2e_test

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

type runEnv struct {
	t         *testing.T
	homeDir   string
	baseURL   string
	token     string
	devctl    string
	clientEnv []string
}

func setupRunEnv(t *testing.T) *runEnv {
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
	srvCmd.Env = append(os.Environ(), "HOME="+homeDir, "DEVD_SECRET_CANARY=super-secret-value")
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
	return &runEnv{t: t, homeDir: homeDir, baseURL: baseURL, token: tok, devctl: devctlPath, clientEnv: cEnv}
}

func (e *runEnv) postRuns(ctx context.Context, payload map[string]any) *http.Response {
	e.t.Helper()
	raw, _ := json.Marshal(payload)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, e.baseURL+"/devd/v1/runs", bytes.NewReader(raw))
	if err != nil {
		e.t.Fatalf("new req: %v", err)
	}
	req.Header.Set("Authorization", "Bearer "+e.token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil && ctx.Err() == nil {
		e.t.Fatalf("POST /devd/v1/runs: %v", err)
	}
	return resp
}

func (e *runEnv) runDevctl(stdin []byte, args ...string) ([]byte, []byte, int) {
	e.t.Helper()
	cmd := exec.Command(e.devctl, args...)
	cmd.Env = e.clientEnv
	if stdin != nil {
		cmd.Stdin = bytes.NewReader(stdin)
	}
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
			e.t.Fatalf("exec devctl: %v", err)
		}
	}
	return outBuf.Bytes(), errBuf.Bytes(), code
}

func isProcessTerminated(pid int) bool {
	if err := syscall.Kill(pid, 0); errors.Is(err, syscall.ESRCH) {
		return true
	}
	statBytes, err := os.ReadFile(filepath.Join("/proc", strconv.Itoa(pid), "stat"))
	if err != nil {
		return os.IsNotExist(err)
	}
	s := string(statBytes)
	idx := strings.LastIndex(s, ") ")
	if idx == -1 || idx+2 >= len(s) {
		return false
	}
	state := s[idx+2]
	return state == 'Z' || state == 'X'
}

func TestForegroundRunsValidationAndPathGuard(t *testing.T) {
	env := setupRunEnv(t)
	outsideDir := t.TempDir()

	cases := []struct {
		name     string
		payload  map[string]any
		wantCode int
		wantErr  string
	}{
		{"both_empty", map[string]any{}, http.StatusBadRequest, "ERR_INVALID_SPEC"},
		{"both_set", map[string]any{"argv": []string{"true"}, "shell": "true"}, http.StatusBadRequest, "ERR_INVALID_SPEC"},
		{"outside_cwd", map[string]any{"argv": []string{"true"}, "cwd": outsideDir}, http.StatusForbidden, "ERR_PATH_OUTSIDE_ROOT"},
		{"missing_cwd", map[string]any{"argv": []string{"true"}, "cwd": "~/does-not-exist"}, http.StatusNotFound, "ERR_NOT_FOUND"},
	}
	for _, tc := range cases {
		resp := env.postRuns(context.Background(), tc.payload)
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != tc.wantCode || !strings.Contains(string(body), tc.wantErr) {
			t.Fatalf("%s: want %d/%s, got %d body=%s", tc.name, tc.wantCode, tc.wantErr, resp.StatusCode, string(body))
		}
	}
}

func TestForegroundRunsExecArgvStdinBinaryAndEnv(t *testing.T) {
	env := setupRunEnv(t)
	subDir := filepath.Join(env.homeDir, "work dir")
	_ = os.MkdirAll(subDir, 0o755)
	_ = os.MkdirAll(filepath.Join(env.homeDir, ".nvm", "versions", "node", "v20.10.0", "bin"), 0o755)
	nvmLatest := filepath.Join(env.homeDir, ".nvm", "versions", "node", "v22.11.0", "bin")
	_ = os.MkdirAll(nvmLatest, 0o755)

	trickyArg := "space 'single' \"double\" \n newline $HOME `uname`"
	stdinData := []byte{0x00, 0x01, 0xfe, 0xff, 'E', 'O', 'F', '\n'}
	rawBinChunk1 := []byte{0x00, 0xff, 0xfe, 0x80, '\r', '\n', 0x1b}
	rawBinChunk2 := []byte{0xde, 0xad, 0xbe, 0xef}

	pyScript := `
import json, os, sys
arg = sys.argv[1]
stdin_bytes = sys.stdin.buffer.read()
meta = {
    "arg": arg,
    "cwd": os.getcwd(),
    "stdin_len": len(stdin_bytes),
    "custom": os.environ.get("CUSTOM_VAR"),
    "unbuf": os.environ.get("PYTHONUNBUFFERED"),
    "path": os.environ.get("PATH", ""),
    "xdg": os.environ.get("XDG_RUNTIME_DIR", ""),
    "leaks": [k for k in os.environ if k.startswith("DEVD_") or "AUTH" in k.upper()],
}
with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump(meta, f)
sys.stdout.buffer.write(bytes([0x00, 0xff, 0xfe, 0x80, 0x0d, 0x0a, 0x1b]))
sys.stdout.buffer.flush()
sys.stderr.write("warn: first alert\n")
sys.stderr.flush()
sys.stdout.buffer.write(bytes([0xde, 0xad, 0xbe, 0xef]))
sys.stdout.buffer.flush()
sys.stderr.write("warn: second alert\n")
sys.exit(17)
`
	metaFile := filepath.Join(subDir, "meta.json")
	stdout, stderr, code := env.runDevctl(
		stdinData,
		"exec", "--cwd", "~/work dir", "--env", "CUSTOM_VAR=val=1", "--stdin", "-",
		"--", "python3", "-c", pyScript, trickyArg, metaFile,
	)
	if code != 17 {
		t.Fatalf("want exit code 17, got %d (stderr=%q)", code, string(stderr))
	}
	wantStdout := append(append([]byte{}, rawBinChunk1...), rawBinChunk2...)
	if !bytes.Equal(stdout, wantStdout) {
		t.Fatalf("binary stdout mismatch: got %x, want %x", stdout, wantStdout)
	}
	if string(stderr) != "warn: first alert\nwarn: second alert\n" {
		t.Fatalf("stderr mismatch: got %q", string(stderr))
	}

	rawMeta, err := os.ReadFile(metaFile)
	if err != nil {
		t.Fatalf("read meta.json: %v", err)
	}
	var meta struct {
		Arg      string   `json:"arg"`
		CWD      string   `json:"cwd"`
		StdinLen int      `json:"stdin_len"`
		Custom   string   `json:"custom"`
		Unbuf    string   `json:"unbuf"`
		Path     string   `json:"path"`
		XDG      string   `json:"xdg"`
		Leaks    []string `json:"leaks"`
	}
	_ = json.Unmarshal(rawMeta, &meta)
	if meta.Arg != trickyArg || meta.CWD != subDir || meta.StdinLen != len(stdinData) || meta.Custom != "val=1" || meta.Unbuf != "1" {
		t.Fatalf("unexpected child execution meta: %+v", meta)
	}
	wantPrefix := strings.Join([]string{
		filepath.Join(env.homeDir, ".local", "bin"),
		filepath.Join(env.homeDir, ".cargo", "bin"),
		nvmLatest,
		"/usr/local/go/bin",
	}, ":")
	if !strings.HasPrefix(meta.Path, wantPrefix) {
		t.Fatalf("PATH %q missing prefix %q", meta.Path, wantPrefix)
	}
	wantXDG := "/run/user/" + strconv.Itoa(os.Getuid())
	if meta.XDG != wantXDG || len(meta.Leaks) > 0 {
		t.Fatalf("env hygiene failed: xdg=%q (want %q), leaks=%v", meta.XDG, wantXDG, meta.Leaks)
	}
}

func TestForegroundRunsShellHeartbeatAndPGIDCleanup(t *testing.T) {
	env := setupRunEnv(t)

	out1, err1, code1 := env.runDevctl(nil, "printf 'shell-arg-ok'")
	if code1 != 0 || string(out1) != "shell-arg-ok" || len(err1) != 0 {
		t.Fatalf("shortcut shell arg failed: code=%d out=%q err=%q", code1, string(out1), string(err1))
	}
	out2, err2, code2 := env.runDevctl([]byte("printf 'stdin-script-ok'\n"))
	if code2 != 0 || string(out2) != "stdin-script-ok" || len(err2) != 0 {
		t.Fatalf("shortcut stdin script failed: code=%d out=%q err=%q", code2, string(out2), string(err2))
	}

	resp := env.postRuns(context.Background(), map[string]any{
		"argv": []string{"python3", "-c", "import time,sys; time.sleep(11.2); sys.stdout.write('done')"},
	})
	rawStream, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if !strings.Contains(string(rawStream), `"event":"heartbeat"`) {
		t.Fatalf("expected at least 1 heartbeat event during 11.2s silent run, got:\n%s", string(rawStream))
	}
	outHB, errHB, codeHB := env.runDevctl(nil, "python3 -c 'import time,sys; time.sleep(10.5); sys.stdout.write(\"clean\")'")
	if codeHB != 0 || string(outHB) != "clean" || len(errHB) != 0 {
		t.Fatalf("heartbeat polluted devctl streams: code=%d out=%q err=%q", codeHB, string(outHB), string(errHB))
	}

	pidFile := filepath.Join(env.homeDir, "grandchild.pid")
	spawnCmd := "python3 -c 'import subprocess,time; p=subprocess.Popen([\"sleep\",\"60\"]); open(\"" + pidFile + "\",\"w\").write(str(p.pid)); time.sleep(60)'"
	tResp := env.postRuns(context.Background(), map[string]any{
		"shell":       spawnCmd,
		"timeout_sec": 1,
	})
	var sawTimedOut bool
	scanner := bufio.NewScanner(tResp.Body)
	for scanner.Scan() {
		if strings.Contains(scanner.Text(), `"timed_out":true`) {
			sawTimedOut = true
		}
	}
	tResp.Body.Close()
	if !sawTimedOut {
		t.Fatalf("expected timed_out:true event on timeout")
	}

	pidRaw, err := os.ReadFile(pidFile)
	if err != nil {
		t.Fatalf("read grandchild pid: %v", err)
	}
	gcPID, _ := strconv.Atoi(strings.TrimSpace(string(pidRaw)))
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if isProcessTerminated(gcPID) {
			return
		}
		time.Sleep(50 * time.Millisecond)
	}
	t.Fatalf("grandchild pid %d still alive after timeout PGID cleanup", gcPID)
}
