//go:build windows

package main

import (
	"os"

	"golang.org/x/sys/windows"
)

func readFileNoFollow(path string) ([]byte, error) {
	if err := checkNotSymlink(path); err != nil {
		return nil, err
	}
	return os.ReadFile(path)
}

func acquireTelemetryFileLock(lockPath string) (func(), error) {
	if err := checkNotSymlink(lockPath); err != nil {
		return nil, err
	}
	f, err := os.OpenFile(lockPath, os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, err
	}
	h := windows.Handle(f.Fd())
	var ol windows.Overlapped
	if err := windows.LockFileEx(h, windows.LOCKFILE_EXCLUSIVE_LOCK, 0, 1, 0, &ol); err != nil {
		_ = f.Close()
		return nil, err
	}
	return func() {
		var uol windows.Overlapped
		_ = windows.UnlockFileEx(h, 0, 1, 0, &uol)
		_ = f.Close()
	}, nil
}
