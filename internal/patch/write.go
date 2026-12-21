package patch

import (
	"errors"
	"fmt"
	"os"
	"strings"

	"devd/internal/pathguard"
)

// WriteOptions specifies parameters for a single-file WriteFile operation.
type WriteOptions struct {
	CWD       string `json:"cwd"`
	Path      string `json:"path"`
	Content   string `json:"content"`
	Overwrite bool   `json:"overwrite"`
	Append    bool   `json:"append"`
}

// WriteResult is the structured JSON response returned by WriteFile.
type WriteResult struct {
	Path  string `json:"path"`
	Mode  string `json:"mode"`
	Bytes int    `json:"bytes"`
	Lines int    `json:"lines"`
}

// WriteFile atomically creates, overwrites, or appends a single file guarded by
// guard and serialized on canonical path via locker.
func WriteFile(guard *pathguard.Guard, locker *PerPathLocker, opts WriteOptions) (*WriteResult, error) {
	if opts.Overwrite && opts.Append {
		return nil, &ApplyError{Kind: ErrKindParse, Err: errors.New("--overwrite and --append are mutually exclusive")}
	}
	if strings.TrimSpace(opts.Path) == "" {
		return nil, &ApplyError{Kind: ErrKindParse, Err: errors.New("path is required")}
	}
	baseCWD, err := resolveBaseCWD(guard, opts.CWD)
	if err != nil {
		return nil, err
	}
	canon, err := resolveWritePath(guard, baseCWD, opts.Path)
	if err != nil {
		return nil, err
	}
	if locker != nil {
		unlock := locker.Lock(canon)
		defer unlock()
	}
	data, modeName, fileMode, err := prepareWritePayload(canon, opts)
	if err != nil {
		return nil, err
	}
	if err := atomicWriteFile(canon, data, fileMode); err != nil {
		var ae *ApplyError
		if errors.As(err, &ae) {
			return nil, err
		}
		return nil, &ApplyError{Kind: ErrKindIO, Err: err}
	}
	return &WriteResult{
		Path:  opts.Path,
		Mode:  modeName,
		Bytes: len(opts.Content),
		Lines: countTextLines(opts.Content),
	}, nil
}

func prepareWritePayload(canon string, opts WriteOptions) ([]byte, string, os.FileMode, error) {
	info, err := os.Stat(canon)
	if errors.Is(err, os.ErrNotExist) {
		return []byte(opts.Content), "created", 0o644, nil
	}
	if err != nil {
		return nil, "", 0, &ApplyError{Kind: ErrKindIO, Err: err}
	}
	if info.IsDir() {
		return nil, "", 0, &ApplyError{Kind: ErrKindParse, Err: fmt.Errorf("path is a directory: %s", opts.Path)}
	}
	if !opts.Overwrite && !opts.Append {
		return nil, "", 0, &ApplyError{
			Kind: ErrKindConflict,
			Err:  fmt.Errorf("file already exists: %s (pass --overwrite, --append, or use edit_file)", opts.Path),
		}
	}
	perm := info.Mode().Perm()
	if opts.Append {
		existing, err := os.ReadFile(canon)
		if err != nil {
			return nil, "", 0, &ApplyError{Kind: ErrKindIO, Err: err}
		}
		combined := make([]byte, 0, len(existing)+len(opts.Content))
		combined = append(combined, existing...)
		combined = append(combined, opts.Content...)
		return combined, "appended", perm, nil
	}
	return []byte(opts.Content), "overwritten", perm, nil
}

func countTextLines(s string) int {
	if s == "" {
		return 0
	}
	n := strings.Count(s, "\n")
	if !strings.HasSuffix(s, "\n") {
		n++
	}
	return n
}
