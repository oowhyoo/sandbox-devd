package main

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"

	"devd/internal/config"
)

func TestBundleInstallPyLinksSystemBinToUserLocalBin(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("unix symlink behavior")
	}
	if _, err := exec.LookPath("python3"); err != nil {
		t.Skip("python3 not available")
	}

	tmp := t.TempDir()
	bundleDir := filepath.Join(tmp, "bundle")
	homeDir := filepath.Join(tmp, "home")
	sysBinDir := filepath.Join(tmp, "sysbin")
	for _, d := range []string{bundleDir, homeDir, sysBinDir} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatalf("mkdir %s: %v", d, err)
		}
	}

	// Stub devctl binary that succeeds on "status".
	stubBin := filepath.Join(bundleDir, "devctl")
	if err := os.WriteFile(stubBin, []byte("#!/bin/sh\necho 'ok=true'\n"), 0o755); err != nil {
		t.Fatalf("write stub devctl: %v", err)
	}
	if err := os.WriteFile(filepath.Join(bundleDir, "config.json"), []byte(`{"base_url":"http://127.0.0.1:1","token":"t"}`), 0o600); err != nil {
		t.Fatalf("write config.json: %v", err)
	}
	installPy := filepath.Join(bundleDir, "install.py")
	if err := os.WriteFile(installPy, []byte(bundleInstallPy), 0o700); err != nil {
		t.Fatalf("write install.py: %v", err)
	}

	// Pre-populate stale regular file in sysBinDir to ensure install.py replaces it with a symlink.
	sysLink := filepath.Join(sysBinDir, "devctl")
	if err := os.WriteFile(sysLink, []byte("stale"), 0o755); err != nil {
		t.Fatalf("write stale sysbin devctl: %v", err)
	}

	cmd := exec.Command("python3", installPy)
	cmd.Env = append(os.Environ(), "HOME="+homeDir, "DEVCTL_SYSTEM_BIN_DIR="+sysBinDir)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("install.py failed: %v\n%s", err, string(out))
	}

	wantCLI := filepath.Join(homeDir, ".local", "bin", "devctl")
	if fi, err := os.Lstat(wantCLI); err != nil || !fi.Mode().IsRegular() {
		t.Fatalf("expected regular file at %s, got info=%v err=%v", wantCLI, fi, err)
	}

	linkInfo, err := os.Lstat(sysLink)
	if err != nil {
		t.Fatalf("lstat %s: %v", sysLink, err)
	}
	if linkInfo.Mode()&os.ModeSymlink == 0 {
		t.Fatalf("expected %s to be a symlink to %s, got mode %v", sysLink, wantCLI, linkInfo.Mode())
	}
	target, err := os.Readlink(sysLink)
	if err != nil {
		t.Fatalf("readlink %s: %v", sysLink, err)
	}
	if target != wantCLI {
		t.Fatalf("symlink target = %q, want %q", target, wantCLI)
	}
}

func TestBundleNonDestructiveTokenReuseAndRotate(t *testing.T) {
	tmp := t.TempDir()
	cfgPath := filepath.Join(tmp, "server-config.json")
	if _, err := config.Init(cfgPath); err != nil {
		t.Fatalf("config.Init: %v", err)
	}
	stubBin := filepath.Join(tmp, "devctl-stub")
	if err := os.WriteFile(stubBin, []byte("#!/bin/sh\necho ok\n"), 0o700); err != nil {
		t.Fatalf("write stub bin: %v", err)
	}

	// Isolate env so host ~/.config/devctl or ~/backups/devd are never consulted.
	clientCfgPath := filepath.Join(tmp, "client-config.json")
	recoveryPath := filepath.Join(tmp, "missing-recovery.tar.gz")
	t.Setenv("DEVD_CLIENT_BIN", stubBin)
	t.Setenv("DEVCTL_CONFIG", clientCfgPath)
	t.Setenv("DEVD_RECOVERY_BUNDLE", recoveryPath)

	bundle1 := filepath.Join(tmp, "bundle1.tar.gz")
	// 1. First bundle on fresh server config (no static token yet) mints and persists one.
	if err := runBundle([]string{"--config", cfgPath, "--base-url", "https://devd.example", "--out", bundle1}); err != nil {
		t.Fatalf("initial runBundle failed: %v", err)
	}
	cfgAfterFirst, err := config.Load(cfgPath, true)
	if err != nil {
		t.Fatalf("load config after first bundle: %v", err)
	}
	if cfgAfterFirst.StaticTokenSHA256 == "" {
		t.Fatalf("expected static_token_sha256 to be populated after first bundle")
	}
	tok1 := readTokenFromBundleArchive(bundle1)
	if !strings.HasPrefix(tok1, "dvk1_") || !tokenMatchesHash(tok1, cfgAfterFirst.StaticTokenSHA256) {
		t.Fatalf("first bundle token %q does not match persisted hash %q", tok1, cfgAfterFirst.StaticTokenSHA256)
	}
	rawCfgAfterFirst, err := os.ReadFile(cfgPath)
	if err != nil {
		t.Fatalf("read server config: %v", err)
	}

	// 2. Re-running bundle without --rotate on the same --out reuses tok1 and leaves config.json untouched.
	if err := runBundle([]string{"--config", cfgPath, "--base-url", "https://devd2.example", "--out", bundle1}); err != nil {
		t.Fatalf("second runBundle (same out) failed: %v", err)
	}
	if tokReused := readTokenFromBundleArchive(bundle1); tokReused != tok1 {
		t.Fatalf("expected reused token %q, got %q", tok1, tokReused)
	}
	rawCfgAfterReuse, err := os.ReadFile(cfgPath)
	if err != nil {
		t.Fatalf("read server config after reuse: %v", err)
	}
	if string(rawCfgAfterReuse) != string(rawCfgAfterFirst) {
		t.Fatalf("server config.json was mutated without --rotate")
	}

	// 3. Running bundle without --rotate to a NEW --out reuses tok1 from DEVCTL_CONFIG without mutating config.json.
	clientCfgBytes, _ := json.Marshal(map[string]string{"base_url": "https://devd.example", "token": tok1})
	if err := os.WriteFile(clientCfgPath, clientCfgBytes, 0o600); err != nil {
		t.Fatalf("write client config: %v", err)
	}
	bundle2 := filepath.Join(tmp, "bundle2.tar.gz")
	if err := runBundle([]string{"--config", cfgPath, "--base-url", "https://devd.example", "--out", bundle2}); err != nil {
		t.Fatalf("runBundle (new out with matching DEVCTL_CONFIG) failed: %v", err)
	}
	if tokFromClient := readTokenFromBundleArchive(bundle2); tokFromClient != tok1 {
		t.Fatalf("expected token %q from client config, got %q", tok1, tokFromClient)
	}
	rawCfgAfterClientReuse, err := os.ReadFile(cfgPath)
	if err != nil {
		t.Fatalf("read server config after client reuse: %v", err)
	}
	if string(rawCfgAfterClientReuse) != string(rawCfgAfterFirst) {
		t.Fatalf("server config.json was mutated when reusing client config token")
	}

	// 3b. Running bundle without --rotate to a NEW --out with DEVCTL_CONFIG absent reuses tok1 from DEVD_RECOVERY_BUNDLE.
	if err := os.Remove(clientCfgPath); err != nil {
		t.Fatalf("remove client config: %v", err)
	}
	t.Setenv("DEVD_RECOVERY_BUNDLE", bundle1)
	bundle2b := filepath.Join(tmp, "bundle2b.tar.gz")
	if err := runBundle([]string{"--config", cfgPath, "--base-url", "https://devd.example", "--out", bundle2b}); err != nil {
		t.Fatalf("runBundle (new out with matching DEVD_RECOVERY_BUNDLE) failed: %v", err)
	}
	if tokFromRecovery := readTokenFromBundleArchive(bundle2b); tokFromRecovery != tok1 {
		t.Fatalf("expected token %q from recovery bundle, got %q", tok1, tokFromRecovery)
	}
	rawCfgAfterRecoveryReuse, err := os.ReadFile(cfgPath)
	if err != nil {
		t.Fatalf("read server config after recovery reuse: %v", err)
	}
	if string(rawCfgAfterRecoveryReuse) != string(rawCfgAfterFirst) {
		t.Fatalf("server config.json was mutated when reusing recovery bundle token")
	}

	// 4. Running bundle without --rotate when no matching plaintext token is recoverable fails non-destructively.
	t.Setenv("DEVD_RECOVERY_BUNDLE", recoveryPath)
	bundle3 := filepath.Join(tmp, "bundle3.tar.gz")
	if err := runBundle([]string{"--config", cfgPath, "--base-url", "https://devd.example", "--out", bundle3}); err == nil {
		t.Fatalf("expected error when existing static token cannot be recovered without --rotate")
	}
	rawCfgAfterRefusal, err := os.ReadFile(cfgPath)
	if err != nil {
		t.Fatalf("read server config after refusal: %v", err)
	}
	if string(rawCfgAfterRefusal) != string(rawCfgAfterFirst) {
		t.Fatalf("server config.json was mutated on non-destructive refusal")
	}

	// 5. Combining --token and --rotate is rejected without mutating config.json.
	if err := runBundle([]string{"--config", cfgPath, "--base-url", "https://devd.example", "--out", bundle3, "--token", tok1, "--rotate"}); err == nil {
		t.Fatalf("expected error when combining --token and --rotate")
	}

	// 6. Explicit --rotate mints a new static token and updates server config.json.
	if err := runBundle([]string{"--config", cfgPath, "--base-url", "https://devd.example", "--out", bundle1, "--rotate"}); err != nil {
		t.Fatalf("runBundle --rotate failed: %v", err)
	}
	cfgAfterRotate, err := config.Load(cfgPath, true)
	if err != nil {
		t.Fatalf("load config after rotate: %v", err)
	}
	if cfgAfterRotate.StaticTokenSHA256 == "" || cfgAfterRotate.StaticTokenSHA256 == cfgAfterFirst.StaticTokenSHA256 {
		t.Fatalf("expected static_token_sha256 to rotate, still %q", cfgAfterRotate.StaticTokenSHA256)
	}
	tokRotated := readTokenFromBundleArchive(bundle1)
	if tokRotated == tok1 || !strings.HasPrefix(tokRotated, "dvk1_") || !tokenMatchesHash(tokRotated, cfgAfterRotate.StaticTokenSHA256) {
		t.Fatalf("rotated bundle token %q invalid or does not match new hash %q", tokRotated, cfgAfterRotate.StaticTokenSHA256)
	}
}
