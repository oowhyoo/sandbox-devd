package main

import (
	_ "embed"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
)

//go:embed sdk/devx.py
var embeddedDevxPy []byte

func resolvePythonUserSite() (string, error) {
	if custom := strings.TrimSpace(os.Getenv("DEVX_SITE_DIR")); custom != "" {
		return custom, nil
	}
	bins := []string{"python3", "python"}
	if runtime.GOOS == "windows" {
		bins = []string{"python", "python3"}
	}
	var lastErr error
	for _, py := range bins {
		out, err := exec.Command(py, "-c", "import site; print(site.getusersitepackages())").Output()
		if err != nil {
			lastErr = err
			continue
		}
		if dir := strings.TrimSpace(string(out)); dir != "" {
			return dir, nil
		}
	}
	if lastErr != nil {
		return "", lastErr
	}
	return "", fmt.Errorf("empty python user site directory")
}

func installEmbeddedSDK(targetDir string) (string, error) {
	dir := strings.TrimSpace(targetDir)
	if dir == "" {
		var err error
		dir, err = resolvePythonUserSite()
		if err != nil {
			return "", err
		}
	}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return "", err
	}
	dst := filepath.Join(dir, "devx.py")
	tmp, err := os.CreateTemp(dir, ".devx-tmp-*")
	if err != nil {
		return "", err
	}
	tmpName := tmp.Name()
	if _, err := tmp.Write(embeddedDevxPy); err != nil {
		_ = tmp.Close()
		_ = os.Remove(tmpName)
		return "", err
	}
	_ = tmp.Close()
	_ = os.Chmod(tmpName, 0o644)
	if err := os.Rename(tmpName, dst); err != nil {
		_ = os.Remove(tmpName)
		return "", err
	}
	return dst, nil
}

func platformClientNames() (daemonName, cliName string) {
	if runtime.GOOS == "windows" {
		return "devctld.exe", "devctl.exe"
	}
	return "devctld", "devctl"
}

func syncExistingCLICopy(src, dst string) {
	if strings.EqualFold(src, dst) {
		return
	}
	if _, err := os.Stat(dst); err == nil {
		_ = copyExecutableAtomic(src, dst)
	}
}

func stageInternalEngineCopy() error {
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	if realExe, rerr := filepath.EvalSymlinks(exe); rerr == nil {
		exe = realExe
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return err
	}
	shareDir := filepath.Join(home, ".local", "share", "devctl")
	if err := os.MkdirAll(shareDir, 0o700); err != nil {
		return err
	}
	daemonName, cliName := platformClientNames()
	daemonDst := filepath.Join(shareDir, daemonName)
	var stageErr error
	if !strings.EqualFold(exe, daemonDst) {
		stageErr = copyExecutableAtomic(exe, daemonDst)
	}
	syncExistingCLICopy(exe, filepath.Join(home, ".local", "bin", cliName))
	if runtime.GOOS != "windows" {
		syncExistingCLICopy(exe, filepath.Join("/usr/local/bin", cliName))
	}
	return stageErr
}

func copyExecutableAtomic(src, dst string) error {
	in, err := os.Open(src)
	if err != nil {
		return err
	}
	defer in.Close()
	tmp, err := os.CreateTemp(filepath.Dir(dst), ".devctld-tmp-*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	if _, err := io.Copy(tmp, in); err != nil {
		_ = tmp.Close()
		_ = os.Remove(tmpName)
		return err
	}
	_ = tmp.Close()
	_ = os.Chmod(tmpName, 0o700)
	if err := replaceRunningBinary(tmpName, dst); err != nil {
		_ = os.Remove(tmpName)
		return err
	}
	return nil
}

func refreshInstalledSDKIfPresent() {
	dir, err := resolvePythonUserSite()
	if err != nil {
		return
	}
	if _, err := os.Stat(filepath.Join(dir, "devx.py")); err == nil {
		_, _ = installEmbeddedSDK(dir)
	}
}

func cmdInstallSDK(args []string) int {
	targetDir := ""
	for i := 0; i < len(args); i++ {
		if args[i] == "--target-dir" && i+1 < len(args) {
			targetDir = args[i+1]
			i++
		} else if strings.HasPrefix(args[i], "--target-dir=") {
			targetDir = strings.TrimPrefix(args[i], "--target-dir=")
		}
	}
	_ = stageInternalEngineCopy()
	dst, err := installEmbeddedSDK(targetDir)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl install-sdk: %v\n", err)
		return 1
	}
	fmt.Printf("installed sdk=%s\n", dst)
	return 0
}
