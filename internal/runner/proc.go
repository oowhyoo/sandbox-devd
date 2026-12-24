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
	"time"

	"devd/internal/pathguard"
)

var (
	ErrInvalidSpec = errors.New("invalid run specification")
	ErrNotFound    = errors.New("target directory or executable not found")
)

func notFoundExecError(prog string) error {
	switch prog {
	case "read_file", "write_file", "edit_file", "push", "pull", "status", "job":
		return fmt.Errorf("%w: executable %s in PATH (hint: '%s' is a devctl subcommand; omit '--')", ErrNotFound, prog, prog)
	default:
		return fmt.Errorf("%w: executable %s in PATH", ErrNotFound, prog)
	}
}

type Spec struct {
	Argv           []string          `json:"argv"`
	Shell          string            `json:"shell"`
	CWD            string            `json:"cwd"`
	Env            map[string]string `json:"env"`
	StdinB64       string            `json:"stdin_b64"`
	TimeoutSec     int               `json:"timeout_sec"`
	Label          string            `json:"label,omitempty"`
	MaxOutputBytes *int              `json:"max_output_bytes,omitempty"`
}

type Prepared struct {
	Prog    string
	Args    []string
	CWD     string
	Env     []string
	Stdin   []byte
	Timeout time.Duration
	Label   string
	cleanup func()
}

func (p *Prepared) Cleanup() {
	if p != nil && p.cleanup != nil {
		p.cleanup()
	}
}

func BuildEnv(homeDir string, overrides map[string]string) []string {
	if homeDir == "" {
		homeDir, _ = os.UserHomeDir()
	}
	uname := currentUsername()
	envMap := platformBaseEnv(homeDir, uname)
	if homeDir != "" {
		rgCfg := filepath.Join(homeDir, ".config", "ripgreprc")
		if info, err := os.Stat(rgCfg); err == nil && !info.IsDir() {
			envMap["RIPGREP_CONFIG_PATH"] = rgCfg
		}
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
		if idx := strings.LastIndex(u.Username, `\`); idx >= 0 && idx+1 < len(u.Username) {
			return u.Username[idx+1:]
		}
		return u.Username
	}
	for _, k := range []string{"USER", "USERNAME"} {
		if v := os.Getenv(k); v != "" {
			return v
		}
	}
	return "unknown"
}

func parseTimeoutAndStdin(spec Spec, defaultSec, maxSec int) (time.Duration, []byte, error) {
	sec := spec.TimeoutSec
	if sec == 0 {
		sec = defaultSec
	}
	if sec < 0 || sec > maxSec {
		return 0, nil, fmt.Errorf("%w: timeout_sec out of range", ErrInvalidSpec)
	}
	if spec.StdinB64 == "" {
		return time.Duration(sec) * time.Second, nil, nil
	}
	stdinBytes, err := base64.StdEncoding.DecodeString(spec.StdinB64)
	if err != nil {
		return 0, nil, fmt.Errorf("%w: invalid stdin_b64", ErrInvalidSpec)
	}
	return time.Duration(sec) * time.Second, stdinBytes, nil
}

func PrepareSpec(guard *pathguard.Guard, spec Spec, defaultTimeoutSec, maxTimeoutSec int) (*Prepared, error) {
	prog, args, cleanupFn, err := resolveCommandMode(spec)
	if err != nil {
		return nil, err
	}
	ok := false
	defer func() {
		if !ok && cleanupFn != nil {
			cleanupFn()
		}
	}()
	timeout, stdinBytes, err := parseTimeoutAndStdin(spec, defaultTimeoutSec, maxTimeoutSec)
	if err != nil {
		return nil, err
	}
	cwd, err := resolveWorkingDir(guard, spec.CWD)
	if err != nil {
		return nil, err
	}
	envSlice := BuildEnv(guard.HomeDir(), spec.Env)
	resolvedProg, resolvedArgs, err := resolveExecutable(prog, args, cwd, envValue(envSlice, "PATH"))
	if err != nil {
		return nil, err
	}
	ok = true
	return &Prepared{
		Prog:    resolvedProg,
		Args:    resolvedArgs,
		CWD:     cwd,
		Env:     envSlice,
		Stdin:   stdinBytes,
		Timeout: timeout,
		Label:   spec.Label,
		cleanup: cleanupFn,
	}, nil
}

func resolveCommandMode(spec Spec) (string, []string, func(), error) {
	hasArgv := len(spec.Argv) > 0
	hasShell := spec.Shell != ""
	if hasArgv == hasShell {
		return "", nil, nil, fmt.Errorf("%w: exactly one of argv or shell is required", ErrInvalidSpec)
	}
	if hasArgv {
		if spec.Argv[0] == "" {
			return "", nil, nil, fmt.Errorf("%w: argv[0] must not be empty", ErrInvalidSpec)
		}
		return spec.Argv[0], spec.Argv[1:], nil, nil
	}
	if strings.TrimSpace(spec.Shell) == "" {
		return "", nil, nil, fmt.Errorf("%w: shell command must not be blank", ErrInvalidSpec)
	}
	return platformShellCommand(spec.Shell)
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
	for _, kv := range envSlice {
		eq := strings.IndexByte(kv, '=')
		if eq > 0 && strings.EqualFold(kv[:eq], key) {
			return kv[eq+1:]
		}
	}
	return ""
}

type Process struct {
	PID     int
	doneCh  chan struct{}
	waitErr error
	plat    platformProc
}

type outputTarget struct {
	writer io.Writer
	pipeR  *os.File
	pipeW  *os.File
	dst    io.Writer
}

func newOutputTarget(dst io.Writer) (outputTarget, error) {
	if f, ok := dst.(*os.File); ok && f != nil {
		return outputTarget{writer: f}, nil
	}
	r, w, err := os.Pipe()
	if err != nil {
		return outputTarget{}, err
	}
	return outputTarget{writer: w, pipeR: r, pipeW: w, dst: dst}, nil
}

func (o outputTarget) closeAll() {
	closeFiles(o.pipeR, o.pipeW)
}

func (o outputTarget) startPump(wg *sync.WaitGroup) {
	closeFiles(o.pipeW)
	if o.pipeR != nil {
		wg.Add(1)
		go pumpPipe(o.pipeR, o.dst, wg)
	}
}

func StartProcessGroup(prep *Prepared, stdout, stderr io.Writer, surviveRestart bool) (*Process, error) {
	outTgt, err := newOutputTarget(stdout)
	if err != nil {
		return nil, err
	}
	errTgt, err := newOutputTarget(stderr)
	if err != nil {
		outTgt.closeAll()
		return nil, err
	}
	inR, inW, err := setupStdinPipe(prep.Stdin)
	if err != nil {
		outTgt.closeAll()
		errTgt.closeAll()
		return nil, err
	}
	cmd := exec.Command(prep.Prog, prep.Args...)
	cmd.Dir = prep.CWD
	cmd.Env = prep.Env
	cmd.Stdout = outTgt.writer
	cmd.Stderr = errTgt.writer
	cmd.Stdin = inR
	configureCmdAttrs(cmd, surviveRestart)
	if err := cmd.Start(); err != nil {
		outTgt.closeAll()
		errTgt.closeAll()
		closeFiles(inR, inW)
		return nil, err
	}
	closeFiles(inR)
	if inW != nil {
		go writeAndClose(inW, prep.Stdin)
	}
	p := &Process{PID: cmd.Process.Pid, doneCh: make(chan struct{})}
	p.plat.postStart(cmd.Process.Pid, surviveRestart)
	var wg sync.WaitGroup
	outTgt.startPump(&wg)
	errTgt.startPump(&wg)
	go func() {
		p.waitErr = cmd.Wait()
		waitPipesWithGrace(&wg, outTgt.pipeR, errTgt.pipeR)
		p.plat.release()
		prep.Cleanup()
		close(p.doneCh)
	}()
	return p, nil
}

func waitPipesWithGrace(wg *sync.WaitGroup, pipeR ...*os.File) {
	done := make(chan struct{})
	go func() {
		wg.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(250 * time.Millisecond):
		closeFiles(pipeR...)
		<-done
	}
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
	p.plat.terminate(p.PID, grace, p.doneCh)
}

func (p *Process) ExitCode(timedOut bool) int {
	code, _, _ := p.ExitInfo(timedOut)
	return code
}

// ExitInfo waits for process completion and returns (exitCode, termReason, exitSig).
func (p *Process) ExitInfo(timedOut bool) (int, string, int) {
	<-p.doneCh
	return platformExitInfo(p.waitErr, timedOut)
}
