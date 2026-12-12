package e2e_test

import (
	"bytes"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func buildTaggedDevctl(t *testing.T, outPath, version string) {
	t.Helper()
	root := filepath.Join("..", "..")
	cmd := exec.Command("go", "build", "-ldflags", "-X main.clientVersion="+version, "-o", outPath, "./cmd/devctl")
	cmd.Dir = root
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("build devctl %s: %v\n%s", version, err, string(out))
	}
}

func runBinary(bin string, env []string, args ...string) (string, string, int) {
	cmd := exec.Command(bin, args...)
	cmd.Env = env
	var outBuf, errBuf bytes.Buffer
	cmd.Stdout = &outBuf
	cmd.Stderr = &errBuf
	err := cmd.Run()
	code := 0
	if err != nil {
		if ee, ok := err.(*exec.ExitError); ok {
			code = ee.ExitCode()
		} else {
			code = -1
		}
	}
	return outBuf.String(), errBuf.String(), code
}

func TestSelfUpdateSynchronousAndShadowedBinary(t *testing.T) {
	env := setupRunEnv(t)

	tmp := t.TempDir()
	oldTemplate := filepath.Join(tmp, "devctl-old-template")
	buildTaggedDevctl(t, oldTemplate, "0.4.1-old")
	oldBytes, err := os.ReadFile(oldTemplate)
	if err != nil {
		t.Fatalf("read old template: %v", err)
	}

	// 1. DEVCTL_NO_SELF_UPDATE=1 must suppress update cleanly
	stalePath := filepath.Join(tmp, "devctl-stale")
	if err := os.WriteFile(stalePath, oldBytes, 0o700); err != nil {
		t.Fatal(err)
	}
	noUpdEnv := append(append([]string{}, env.clientEnv...), "DEVCTL_NO_SELF_UPDATE=1")
	out, stderr, code := runBinary(stalePath, noUpdEnv, "status")
	if code != 0 || !strings.Contains(out, "client_version=0.4.1-old") || strings.Contains(out, "client_updated=true") {
		t.Fatalf("unexpected no-update status: code=%d out=%q stderr=%q", code, out, stderr)
	}

	// 2. Normal status must update synchronously before returning
	out, stderr, code = runBinary(stalePath, env.clientEnv, "status")
	if code != 0 || !strings.Contains(out, "client_version=0.4.1-old") || !strings.Contains(out, "client_updated=true") {
		t.Fatalf("expected synchronous self-update: code=%d out=%q stderr=%q", code, out, stderr)
	}

	// 3. Immediate next invocation (zero sleep) must already run the new binary
	out, stderr, code = runBinary(stalePath, env.clientEnv, "status")
	if code != 0 || strings.Contains(out, "client_version=0.4.1-old") || strings.Contains(out, "client_updated=true") {
		t.Fatalf("expected updated binary on immediate next call: code=%d out=%q stderr=%q", code, out, stderr)
	}

	// 4. Shadowed stale binary sharing the already-updated pool daemon must STILL self-update
	shadowPath := filepath.Join(tmp, "devctl-shadow")
	if err := os.WriteFile(shadowPath, oldBytes, 0o700); err != nil {
		t.Fatal(err)
	}
	out, stderr, code = runBinary(shadowPath, env.clientEnv, "status")
	if code != 0 || !strings.Contains(out, "client_version=0.4.1-old") || !strings.Contains(out, "client_updated=true") {
		t.Fatalf("expected shadowed stale binary to self-update: code=%d out=%q stderr=%q", code, out, stderr)
	}
	out, stderr, code = runBinary(shadowPath, env.clientEnv, "status")
	if code != 0 || strings.Contains(out, "client_version=0.4.1-old") || strings.Contains(out, "client_updated=true") {
		t.Fatalf("expected shadowed binary to be updated on next call: code=%d out=%q stderr=%q", code, out, stderr)
	}
}
