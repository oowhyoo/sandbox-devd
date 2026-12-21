//go:build windows

package runner

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"
	"unsafe"

	"devd/internal/audit"
	"golang.org/x/sys/windows"
)

type platformProc struct {
	mu  sync.Mutex
	job windows.Handle
}

func (p *platformProc) postStart(pid int, surviveRestart bool) {
	job, err := windows.CreateJobObject(nil, nil)
	if err != nil {
		return
	}
	var flags uint32 = windows.JOB_OBJECT_LIMIT_BREAKAWAY_OK
	if !surviveRestart {
		flags |= windows.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
	}
	info := windows.JOBOBJECT_EXTENDED_LIMIT_INFORMATION{
		BasicLimitInformation: windows.JOBOBJECT_BASIC_LIMIT_INFORMATION{LimitFlags: flags},
	}
	_, _ = windows.SetInformationJobObject(
		job,
		windows.JobObjectExtendedLimitInformation,
		uintptr(unsafe.Pointer(&info)),
		uint32(unsafe.Sizeof(info)),
	)
	procHandle, err := windows.OpenProcess(windows.PROCESS_SET_QUOTA|windows.PROCESS_TERMINATE, false, uint32(pid))
	if err != nil {
		_ = windows.CloseHandle(job)
		return
	}
	defer windows.CloseHandle(procHandle)
	if windows.AssignProcessToJobObject(job, procHandle) != nil {
		_ = windows.CloseHandle(job)
		return
	}
	p.mu.Lock()
	p.job = job
	p.mu.Unlock()
}

func (p *platformProc) release() {
	p.mu.Lock()
	j := p.job
	p.job = 0
	p.mu.Unlock()
	if j != 0 {
		_ = windows.CloseHandle(j)
	}
}

func (p *platformProc) terminate(pid int, _ time.Duration, doneCh <-chan struct{}) {
	p.mu.Lock()
	j := p.job
	p.mu.Unlock()
	if j != 0 {
		_ = windows.TerminateJobObject(j, 143)
	} else if h, err := windows.OpenProcess(windows.PROCESS_TERMINATE, false, uint32(pid)); err == nil {
		_ = windows.TerminateProcess(h, 143)
		_ = windows.CloseHandle(h)
	}
	<-doneCh
}

func configureCmdAttrs(cmd *exec.Cmd, surviveRestart bool) {
	flags := uint32(windows.CREATE_NEW_PROCESS_GROUP)
	if surviveRestart {
		flags |= windows.CREATE_BREAKAWAY_FROM_JOB
	}
	cmd.SysProcAttr = &syscall.SysProcAttr{CreationFlags: flags}
}

var passthroughWinEnvKeys = []string{
	"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT",
	"APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
	"COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "TEMP", "TMP",
	"HOMEDRIVE", "HOMEPATH", "OS", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
}

func platformBaseEnv(homeDir, uname string) map[string]string {
	envMap := map[string]string{
		"HOME":             homeDir,
		"USERPROFILE":      homeDir,
		"USER":             uname,
		"USERNAME":         uname,
		"PYTHONUNBUFFERED": "1",
		"PYTHONIOENCODING": "utf-8",
		"PATH":             buildWindowsPath(homeDir),
	}
	for _, k := range passthroughWinEnvKeys {
		if v := os.Getenv(k); v != "" {
			envMap[k] = v
		}
	}
	return envMap
}

func buildWindowsPath(homeDir string) string {
	entries := []string{
		filepath.Join(homeDir, ".local", "bin"),
		filepath.Join(homeDir, ".cargo", "bin"),
	}
	seen := make(map[string]bool, 16)
	var dedup []string
	for _, dir := range append(entries, filepath.SplitList(os.Getenv("PATH"))...) {
		norm := strings.ToLower(strings.TrimRight(strings.TrimSpace(dir), `\/`))
		if norm != "" && !seen[norm] {
			seen[norm] = true
			dedup = append(dedup, dir)
		}
	}
	return strings.Join(dedup, ";")
}

func platformShellCommand(shellScript string) (string, []string, func(), error) {
	tmpFile, err := os.CreateTemp("", "devd-ps-*.ps1")
	if err != nil {
		return "", nil, nil, err
	}
	tmpPath := tmpFile.Name()
	prelude := "if ($PSVersionTable.PSVersion.Major -ge 7) { $PSStyle.OutputRendering = 'PlainText' }\r\n" +
		"$OutputEncoding = [System.Text.UTF8Encoding]::new($false)\r\n" +
		"try { [Console]::InputEncoding = [Console]::OutputEncoding = $OutputEncoding } catch {}\r\n" +
		"$ErrorActionPreference = 'Stop'\r\n"
	content := append([]byte{0xEF, 0xBB, 0xBF}, []byte(prelude+shellScript+"\r\n")...)
	if _, err := tmpFile.Write(content); err != nil {
		_ = tmpFile.Close()
		_ = os.Remove(tmpPath)
		return "", nil, nil, err
	}
	_ = tmpFile.Close()
	cleanup := func() { _ = os.Remove(tmpPath) }
	pwsh := findPowerShellExe()
	args := []string{"-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-OutputFormat", "Text", "-File", tmpPath}
	return pwsh, args, cleanup, nil
}

func findPowerShellExe() string {
	if localApp := os.Getenv("LOCALAPPDATA"); localApp != "" {
		cand := filepath.Join(localApp, "Microsoft", "WindowsApps", "pwsh.exe")
		if _, err := os.Stat(cand); err == nil {
			return cand
		}
	}
	if p, err := exec.LookPath("pwsh.exe"); err == nil {
		return p
	}
	sysRoot := os.Getenv("SYSTEMROOT")
	if sysRoot == "" {
		sysRoot = `C:\Windows`
	}
	return filepath.Join(sysRoot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
}

func resolveExecutable(prog string, args []string, cwd, pathVal string) (string, []string, error) {
	if strings.EqualFold(prog, "python3") || strings.EqualFold(prog, "python3.exe") {
		if py, ok := findRealWindowsPython(pathVal); ok {
			return py, args, nil
		}
	}
	exts := windowsPathExts()
	if strings.ContainsAny(prog, `\/`) {
		cand := filepath.FromSlash(prog)
		if !filepath.IsAbs(cand) {
			cand = filepath.Join(cwd, cand)
		}
		if found, ok := matchWithExts(cand, exts, false); ok {
			return found, args, nil
		}
		return "", nil, fmt.Errorf("%w: executable %s", ErrNotFound, prog)
	}
	for _, dir := range filepath.SplitList(pathVal) {
		if found, ok := matchWithExts(filepath.Join(dir, prog), exts, false); ok {
			return found, args, nil
		}
	}
	return "", nil, fmt.Errorf("%w: executable %s in PATH", ErrNotFound, prog)
}

func findRealWindowsPython(pathVal string) (string, bool) {
	exts := []string{".exe", ""}
	for _, name := range []string{"python", "python3"} {
		for _, dir := range filepath.SplitList(pathVal) {
			if found, ok := matchWithExts(filepath.Join(dir, name), exts, true); ok {
				return found, true
			}
		}
	}
	return "", false
}

func windowsPathExts() []string {
	raw := os.Getenv("PATHEXT")
	if raw == "" {
		raw = ".COM;.EXE;.BAT;.CMD"
	}
	var out []string
	for _, e := range strings.Split(strings.ToLower(raw), ";") {
		if e != "" {
			out = append(out, e)
		}
	}
	return out
}

func matchWithExts(base string, exts []string, skipZeroByteStub bool) (string, bool) {
	hasExt := filepath.Ext(base) != ""
	candidates := []string{base}
	if !hasExt {
		for _, e := range exts {
			candidates = append(candidates, base+e)
		}
	}
	for _, c := range candidates {
		info, err := os.Stat(c)
		if err != nil || info.IsDir() {
			continue
		}
		if skipZeroByteStub && (info.Size() == 0 || strings.Contains(strings.ToLower(c), `\windowsapps\python`)) {
			continue
		}
		return c, true
	}
	return "", false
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
		if code := exitErr.ExitCode(); code >= 0 {
			return code, audit.TermExit, 0
		}
	}
	return 1, audit.TermExit, 0
}
