package runner

import (
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"syscall"
	"time"

	"devd/internal/pathguard"
)

var (
	ErrInvalidSpec = errors.New("invalid run specification")
	ErrNotFound    = errors.New("target directory or executable not found")
)

type Spec struct {
	Argv       []string          `json:"argv"`
	Shell      string            `json:"shell"`
	CWD        string            `json:"cwd"`
	Env        map[string]string `json:"env"`
	StdinB64   string            `json:"stdin_b64"`
	TimeoutSec int               `json:"timeout_sec"`
	Label      string            `json:"label,omitempty"`
}

type Prepared struct {
	Prog    string
	Args    []string
	CWD     string
	Env     []string
	Stdin   []byte
	Timeout time.Duration
	Label   string
}

func BuildEnv(homeDir string, overrides map[string]string) []string {
	if homeDir == "" {
		homeDir, _ = os.UserHomeDir()
	}
	uname := currentUsername()
	envMap := map[string]string{
		"HOME":             homeDir,
		"USER":             uname,
		"LOGNAME":          uname,
		"LANG":             "C.UTF-8",
		"PYTHONUNBUFFERED": "1",
		"XDG_RUNTIME_DIR":  fmt.Sprintf("/run/user/%d", os.Getuid()),
		"PATH":             buildDeveloperPath(homeDir),
	}
	for k, v := range overrides {
		if k != "" && !strings.Contains(k, "=") && !isScrubbedKey(k) {
			envMap[k] = v
		}
	}
	out := make([]string, 0, len(envMap))
	for k, v := range envMap {
		out = append(out, k+"="+v)
	}
	slices.Sort(out)
	return out
}

func isScrubbedKey(key string) bool {
	upper := strings.ToUpper(key)
	return strings.HasPrefix(upper, "DEVD_") || upper == "AUTHORIZATION"
}

func currentUsername() string {
	if u, err := user.Current(); err == nil && u.Username != "" {
		return u.Username
	}
	if envUser := os.Getenv("USER"); envUser != "" {
		return envUser
	}
	return "unknown"
}

func buildDeveloperPath(homeDir string) string {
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

func PrepareSpec(guard *pathguard.Guard, spec Spec, defaultTimeoutSec, maxTimeoutSec int) (*Prepared, error) {
	prog, args, err := resolveCommandMode(spec)
	if err != nil {
		return nil, err
	}
	timeoutSec := spec.TimeoutSec
	if timeoutSec == 0 {
		timeoutSec = defaultTimeoutSec
	}
	if timeoutSec < 0 || timeoutSec > maxTimeoutSec {
		return nil, fmt.Errorf("%w: timeout_sec out of range", ErrInvalidSpec)
	}
	var stdinBytes []byte
	if spec.StdinB64 != "" {
		stdinBytes, err = base64.StdEncoding.DecodeString(spec.StdinB64)
		if err != nil {
			return nil, fmt.Errorf("%w: invalid stdin_b64", ErrInvalidSpec)
		}
	}
	cwd, err := resolveWorkingDir(guard, spec.CWD)
	if err != nil {
		return nil, err
	}
	envSlice := BuildEnv(guard.HomeDir(), spec.Env)
	resolvedProg, err := lookPathInEnv(prog, cwd, envValue(envSlice, "PATH"))
	if err != nil {
		return nil, err
	}
	return &Prepared{
		Prog:    resolvedProg,
		Args:    args,
		CWD:     cwd,
		Env:     envSlice,
		Stdin:   stdinBytes,
		Timeout: time.Duration(timeoutSec) * time.Second,
		Label:   spec.Label,
	}, nil
}

func resolveCommandMode(spec Spec) (string, []string, error) {
	hasArgv := len(spec.Argv) > 0
	hasShell := spec.Shell != ""
	if hasArgv == hasShell {
		return "", nil, fmt.Errorf("%w: exactly one of argv or shell is required", ErrInvalidSpec)
	}
	if hasArgv {
		if spec.Argv[0] == "" {
			return "", nil, fmt.Errorf("%w: argv[0] must not be empty", ErrInvalidSpec)
		}
		return spec.Argv[0], spec.Argv[1:], nil
	}
	if strings.TrimSpace(spec.Shell) == "" {
		return "", nil, fmt.Errorf("%w: shell command must not be blank", ErrInvalidSpec)
	}
	return "/bin/bash", []string{"-eo", "pipefail", "-c", spec.Shell}, nil
}

func resolveWorkingDir(guard *pathguard.Guard, rawCWD string) (string, error) {
	target := strings.TrimSpace(rawCWD)
	if target == "" {
		target = guard.HomeDir()
	}
	canon, err := guard.ResolveRead(target)
	if err != nil {
		return "", err
	}
	info, err := os.Stat(canon)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return "", fmt.Errorf("%w: cwd %s does not exist", ErrNotFound, canon)
		}
		return "", err
	}
	if !info.IsDir() {
		return "", fmt.Errorf("%w: cwd %s is not a directory", ErrInvalidSpec, canon)
	}
	return canon, nil
}

func envValue(envSlice []string, key string) string {
	prefix := key + "="
	for _, kv := range envSlice {
		if strings.HasPrefix(kv, prefix) {
			return kv[len(prefix):]
		}
	}
	return ""
}

func lookPathInEnv(prog, cwd, pathVal string) (string, error) {
	if strings.Contains(prog, "/") {
		cand := prog
		if !filepath.IsAbs(cand) {
			cand = filepath.Join(cwd, cand)
		}
		if isExecutableFile(cand) {
			return cand, nil
		}
		return "", fmt.Errorf("%w: executable %s", ErrNotFound, prog)
	}
	for _, dir := range filepath.SplitList(pathVal) {
		cand := filepath.Join(dir, prog)
		if isExecutableFile(cand) {
			return cand, nil
		}
	}
	return "", fmt.Errorf("%w: executable %s in PATH", ErrNotFound, prog)
}

func isExecutableFile(path string) bool {
	info, err := os.Stat(path)
	return err == nil && !info.IsDir() && info.Mode()&0o111 != 0
}

type Process struct {
	PID     int
	doneCh  chan struct{}
	waitErr error
}

func StartProcessGroup(prep *Prepared, stdout, stderr io.Writer) (*Process, error) {
	outR, outW, err := os.Pipe()
	if err != nil {
		return nil, err
	}
	errR, errW, err := os.Pipe()
	if err != nil {
		closeFiles(outR, outW)
		return nil, err
	}
	inR, inW, err := setupStdinPipe(prep.Stdin)
	if err != nil {
		closeFiles(outR, outW, errR, errW)
		return nil, err
	}
	cmd := exec.Command(prep.Prog, prep.Args...)
	cmd.Dir = prep.CWD
	cmd.Env = prep.Env
	cmd.Stdout = outW
	cmd.Stderr = errW
	cmd.Stdin = inR
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	if err := cmd.Start(); err != nil {
		closeFiles(outR, outW, errR, errW, inR, inW)
		return nil, err
	}
	closeFiles(outW, errW, inR)
	if inW != nil {
		go writeAndClose(inW, prep.Stdin)
	}
	p := &Process{PID: cmd.Process.Pid, doneCh: make(chan struct{})}
	var wg sync.WaitGroup
	wg.Add(2)
	go pumpPipe(outR, stdout, &wg)
	go pumpPipe(errR, stderr, &wg)
	go func() {
		p.waitErr = cmd.Wait()
		wg.Wait()
		close(p.doneCh)
	}()
	return p, nil
}

func setupStdinPipe(data []byte) (*os.File, *os.File, error) {
	if len(data) == 0 {
		return nil, nil, nil
	}
	return os.Pipe()
}

func closeFiles(files ...*os.File) {
	for _, f := range files {
		if f != nil {
			_ = f.Close()
		}
	}
}

func writeAndClose(w *os.File, data []byte) {
	_, _ = w.Write(data)
	_ = w.Close()
}

func pumpPipe(r *os.File, dst io.Writer, wg *sync.WaitGroup) {
	defer wg.Done()
	defer r.Close()
	buf := make([]byte, 16384)
	for {
		n, err := r.Read(buf)
		if n > 0 && dst != nil {
			_, _ = dst.Write(buf[:n])
		}
		if err != nil {
			return
		}
	}
}

func (p *Process) Done() <-chan struct{} {
	return p.doneCh
}

func (p *Process) Terminate(grace time.Duration) {
	select {
	case <-p.doneCh:
		return
	default:
	}
	_ = syscall.Kill(-p.PID, syscall.SIGTERM)
	select {
	case <-p.doneCh:
		return
	case <-time.After(grace):
		_ = syscall.Kill(-p.PID, syscall.SIGKILL)
		<-p.doneCh
	}
}

func (p *Process) ExitCode(timedOut bool) int {
	<-p.doneCh
	if p.waitErr == nil {
		if timedOut {
			return 124
		}
		return 0
	}
	var exitErr *exec.ExitError
	if errors.As(p.waitErr, &exitErr) {
		if ws, ok := exitErr.Sys().(syscall.WaitStatus); ok && ws.Signaled() {
			return 128 + int(ws.Signal())
		}
		if code := exitErr.ExitCode(); code >= 0 {
			return code
		}
	}
	return 1
}
