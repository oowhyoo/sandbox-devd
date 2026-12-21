package patch

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"

	"devd/internal/pathguard"
)

// ApplyErrorKind classifies file primitive failures for HTTP status mapping.
type ApplyErrorKind int

const (
	ErrKindParse ApplyErrorKind = iota
	ErrKindMatch
	ErrKindForbidden
	ErrKindNotFound
	ErrKindConflict
	ErrKindIO
)

// ApplyError carries a classified error from file primitive operations.
type ApplyError struct {
	Kind ApplyErrorKind
	Err  error
}

func (e *ApplyError) Error() string { return e.Err.Error() }
func (e *ApplyError) Unwrap() error { return e.Err }

func resolveBaseCWD(guard *pathguard.Guard, cwd string) (string, error) {
	if strings.TrimSpace(cwd) == "" {
		return guard.HomeDir(), nil
	}
	canon, err := guard.ResolveRead(cwd)
	if err != nil {
		return "", &ApplyError{Kind: ErrKindForbidden, Err: err}
	}
	return canon, nil
}

func resolveWritePath(guard *pathguard.Guard, baseCWD, rawPath string) (string, error) {
	canon, err := guard.ResolveWrite(joinTargetPath(baseCWD, rawPath))
	if err != nil {
		return "", &ApplyError{Kind: ErrKindForbidden, Err: err}
	}
	return canon, nil
}

func resolveReadPath(guard *pathguard.Guard, baseCWD, rawPath string) (string, error) {
	canon, err := guard.ResolveRead(joinTargetPath(baseCWD, rawPath))
	if err != nil {
		return "", &ApplyError{Kind: ErrKindForbidden, Err: err}
	}
	return canon, nil
}

func joinTargetPath(baseCWD, rawPath string) string {
	trimmed := strings.TrimSpace(rawPath)
	if trimmed == "~" || strings.HasPrefix(trimmed, "~/") || strings.HasPrefix(trimmed, `~\`) || filepath.IsAbs(trimmed) {
		return trimmed
	}
	return filepath.Join(baseCWD, filepath.FromSlash(trimmed))
}

func wrapWriteErr(target string, err error) error {
	if err == nil {
		return nil
	}
	if errors.Is(err, os.ErrPermission) {
		return &ApplyError{
			Kind: ErrKindForbidden,
			Err:  fmt.Errorf("permission denied writing %s (check directory/file ownership and permissions): %w", target, err),
		}
	}
	return err
}

func atomicWriteFile(target string, data []byte, mode os.FileMode) error {
	if mode == 0 {
		mode = 0o644
	}
	if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
		return wrapWriteErr(target, err)
	}
	tmp, err := os.CreateTemp(filepath.Dir(target), ".devd-write-*")
	if err != nil {
		return wrapWriteErr(target, err)
	}
	tmpName := tmp.Name()
	ok := false
	defer func() {
		_ = tmp.Close()
		if !ok {
			_ = os.Remove(tmpName)
		}
	}()
	if _, err := tmp.Write(data); err != nil {
		return wrapWriteErr(target, err)
	}
	if err := tmp.Close(); err != nil {
		return wrapWriteErr(target, err)
	}
	_ = os.Chmod(tmpName, mode)
	if err := renameAtomic(tmpName, target); err != nil {
		return wrapWriteErr(target, err)
	}
	ok = true
	return nil
}

func renameAtomic(src, dst string) error {
	err := os.Rename(src, dst)
	if err != nil && runtime.GOOS == "windows" {
		_ = os.Remove(dst)
		return os.Rename(src, dst)
	}
	return err
}
