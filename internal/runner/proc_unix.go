//go:build !windows

package runner

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"time"

	"devd/internal/audit"
	"golang.org/x/sys/unix"
)

type platformProc struct{}

func (platformProc) postStart(int, bool) {}
func (platformProc) release()            {}

func (platformProc) terminate(pid int, grace time.Duration, doneCh <-chan struct{}) {
	_ = unix.Kill(-pid, unix.SIGTERM)
	select {
	case <-doneCh:
		return
	case <-time.After(grace):
		_ = unix.Kill(-pid, unix.SIGKILL)
		<-doneCh
	}
}

func configureCmdAttrs(cmd *exec.Cmd, _ bool) {
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
}

func platformBaseEnv(homeDir, uname string) map[string]string {
	envMap := map[string]string{
		"HOME":             homeDir,
		"USER":             uname,
		"LOGNAME":          uname,
		"LANG":             "C.UTF-8",
		"PYTHONUNBUFFERED": "1",
		"PATH":             buildUnixPath(homeDir),
	}
	if uid := os.Getuid(); uid >= 0 {
		envMap["XDG_RUNTIME_DIR"] = fmt.Sprintf("/run/user/%d", uid)
	}
	return envMap
}

func buildUnixPath(homeDir string) string {
	entries := []string{
		filepath.Join(homeDir, ".local", "bin"),
		filepath.Join(homeDir, ".cargo", "bin"),
	}
	if nvmMatches, _ := filepath.Glob(filepath.Join(homeDir, ".nvm", "versions", "node", "*", "bin")); len(nvmMatches) > 0 {
		slices.Sort(nvmMatches)
		entries = append(entries, nvmMatches[len(nvmMatches)-1])
	}
	entries = append(entries, "/usr/local/go/bin")
	sysPath := os.Getenv("PATH") + ":/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
	seen := make(map[string]bool, len(entries)+8)
	var dedup []string
	for _, dir := range append(entries, filepath.SplitList(sysPath)...) {
		if dir != "" && !seen[dir] {
			seen[dir] = true
			dedup = append(dedup, dir)
		}
	}
	return strings.Join(dedup, ":")
}

func platformShellCommand(shellScript string) (string, []string, func(), error) {
	return "/bin/bash", []string{"-e", "-c", shellScript}, nil, nil
}

func resolveExecutable(prog string, args []string, cwd, pathVal string) (string, []string, error) {
	if strings.Contains(prog, "/") {
		cand := prog
		if strings.HasPrefix(cand, "~/") {
			if home, err := os.UserHomeDir(); err == nil && home != "" {
				cand = filepath.Join(home, cand[2:])
			}
		}
		if !filepath.IsAbs(cand) {
			cand = filepath.Join(cwd, cand)
		}
		if isUnixExec(cand) {
			return cand, args, nil
		}
		return "", nil, fmt.Errorf("%w: executable %s", ErrNotFound, prog)
	}
	for _, dir := range filepath.SplitList(pathVal) {
		cand := filepath.Join(dir, prog)
		if isUnixExec(cand) {
			return cand, args, nil
		}
	}
	return "", nil, fmt.Errorf("%w: executable %s in PATH", ErrNotFound, prog)
}

func isUnixExec(path string) bool {
	info, err := os.Stat(path)
	return err == nil && !info.IsDir() && info.Mode()&0o111 != 0
}

func platformExitCode(waitErr error, timedOut bool) int {
	code, _, _ := platformExitInfo(waitErr, timedOut)
	return code
}

func platformExitInfo(waitErr error, timedOut bool) (int, string, int) {
	if timedOut {
		return 124, audit.TermTimeout, 0
	}
	if waitErr == nil {
		return 0, audit.TermExit, 0
	}
	var exitErr *exec.ExitError
	if errors.As(waitErr, &exitErr) {
		if ws, ok := exitErr.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
			sig := int(ws.Signal())
			return 128 + sig, audit.TermSignal, sig
		}
		if code := exitErr.ExitCode(); code >= 0 {
			return code, audit.TermExit, 0
		}
	}
	return 1, audit.TermExit, 0
}
