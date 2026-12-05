//go:build windows

package main

import (
	"os"
	"os/exec"
	"syscall"

	"golang.org/x/sys/windows"
)

func setDetachedDaemonAttrs(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{
		CreationFlags: windows.DETACHED_PROCESS | windows.CREATE_NEW_PROCESS_GROUP,
	}
}

func replaceRunningBinary(tmpName, targetPath string) error {
	oldPath := targetPath + ".old"
	_ = os.Remove(oldPath)
	if _, err := os.Stat(targetPath); err == nil {
		if err := os.Rename(targetPath, oldPath); err != nil {
			return err
		}
	}
	if err := os.Rename(tmpName, targetPath); err != nil {
		_ = os.Rename(oldPath, targetPath)
		return err
	}
	_ = os.Remove(oldPath)
	return nil
}
