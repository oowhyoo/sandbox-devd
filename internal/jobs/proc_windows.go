//go:build windows

package jobs

import (
	"os/exec"
	"strconv"
	"time"

	"golang.org/x/sys/windows"
)

const stillActiveExitCode = 259

func readProcStartTicks(pid int) (ticks uint64, zombie bool, ok bool) {
	if pid <= 0 {
		return 0, false, false
	}
	h, err := windows.OpenProcess(windows.PROCESS_QUERY_LIMITED_INFORMATION, false, uint32(pid))
	if err != nil {
		return 0, false, false
	}
	defer windows.CloseHandle(h)

	var creation, exit, kernel, user windows.Filetime
	if err := windows.GetProcessTimes(h, &creation, &exit, &kernel, &user); err != nil {
		return 0, false, false
	}
	var code uint32
	if err := windows.GetExitCodeProcess(h, &code); err != nil {
		return 0, false, false
	}
	ft := uint64(creation.HighDateTime)<<32 | uint64(creation.LowDateTime)
	return ft, code != stillActiveExitCode, true
}

func isRecoveredProcAlive(pid int, expectedTicks uint64) bool {
	if pid <= 4 {
		return false
	}
	ticks, exited, ok := readProcStartTicks(pid)
	return ok && !exited && (expectedTicks == 0 || ticks == expectedTicks)
}

func terminateProcessGroup(pid int, _ time.Duration) {
	if pid <= 4 {
		return
	}
	_ = exec.Command("taskkill.exe", "/T", "/F", "/PID", strconv.Itoa(pid)).Run()
}
