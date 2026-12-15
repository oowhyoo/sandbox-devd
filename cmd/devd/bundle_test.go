package main

import (
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"testing"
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
