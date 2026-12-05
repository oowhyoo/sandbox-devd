//go:build windows

package e2e_test

import (
	"os/exec"
	"strconv"

	"golang.org/x/sys/windows"
)

func isProcessTerminated(pid int) bool {
	if pid <= 0 {
		return true
	}
	h, err := windows.OpenProcess(windows.PROCESS_QUERY_LIMITED_INFORMATION, false, uint32(pid))
	if err != nil {
		return true
	}
	defer windows.CloseHandle(h)
	var code uint32
	if err := windows.GetExitCodeProcess(h, &code); err != nil {
		return true
	}
	return code != 259
}

func forceKillGroup(pid int) {
	if pid > 4 {
		_ = exec.Command("taskkill.exe", "/T", "/F", "/PID", strconv.Itoa(pid)).Run()
	}
}
