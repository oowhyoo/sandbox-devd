//go:build !windows

package jobs

import (
	"errors"
	"os"
	"path/filepath"
	"strconv"
	"time"

	"golang.org/x/sys/unix"
)

func readProcStartTicks(pid int) (ticks uint64, zombie bool, ok bool) {
	if pid <= 0 {
		return 0, false, false
	}
	raw, err := os.ReadFile(filepath.Join("/proc", strconv.Itoa(pid), "stat"))
	if err != nil {
		return 0, false, false
	}
	return parseProcStat(string(raw))
}

func isRecoveredProcAlive(pid int, expectedTicks uint64) bool {
	if pid <= 1 || unix.Kill(pid, 0) != nil {
		return false
	}
	ticks, zombie, ok := readProcStartTicks(pid)
	return ok && !zombie && (expectedTicks == 0 || ticks == expectedTicks)
}

func terminateProcessGroup(pid int, grace time.Duration) {
	if pid <= 1 || errors.Is(unix.Kill(-pid, unix.SIGTERM), unix.ESRCH) {
		return
	}
	for dl := time.Now().Add(grace); time.Now().Before(dl); time.Sleep(20 * time.Millisecond) {
		if unix.Kill(-pid, 0) != nil {
			return
		}
	}
	_ = unix.Kill(-pid, unix.SIGKILL)
	for dl := time.Now().Add(100 * time.Millisecond); time.Now().Before(dl) && unix.Kill(-pid, 0) == nil; time.Sleep(20 * time.Millisecond) {
	}
}
