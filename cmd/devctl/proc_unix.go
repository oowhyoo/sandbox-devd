//go:build !windows

package main

import (
	"os"
	"os/exec"
	"syscall"
)

func setDetachedDaemonAttrs(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
}

func replaceRunningBinary(tmpName, targetPath string) error {
	return os.Rename(tmpName, targetPath)
}
