package archiveio

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
)

const (
	MaxArchiveBytes int64 = 2 << 30
	MinGzipBytes    int64 = 4096
)

var DefaultExcludedNames = map[string]bool{
	".git":         true,
	"node_modules": true,
	"__pycache__":  true,
	".venv":        true,
	"target":       true,
}

var precompressedExts = map[string]bool{
	".gz": true, ".tgz": true, ".zip": true, ".zst": true, ".bz2": true,
	".xz": true, ".7z": true, ".br": true, ".png": true, ".jpg": true,
	".jpeg": true, ".webp": true, ".gif": true, ".mp4": true, ".mkv": true,
	".mp3": true, ".flac": true, ".pdf": true, ".woff2": true,
}

var (
	ErrTooLarge            = errors.New("artifact exceeds size limit")
	ErrChecksumMismatch    = errors.New("sha256 mismatch")
	ErrStreamInterrupted   = errors.New("stream interrupted")
	ErrUnsupportedTarEntry = errors.New("unsupported tar entry type")
	ErrPathEscapesRoot     = errors.New("path escapes target root")
)

func ShouldCompressExt(path string) bool {
	return !precompressedExts[strings.ToLower(filepath.Ext(path))]
}

type WriteAtomicOpts struct {
	TargetPath  string
	Perm        os.FileMode
	ExpectedSHA string
	MaxBytes    int64
	TempPrefix  string
}

func WriteAtomicVerified(r io.Reader, opts WriteAtomicOpts) (int64, string, error) {
	parent := filepath.Dir(opts.TargetPath)
	prefix := opts.TempPrefix
	if prefix == "" {
		prefix = ".devd-tmp-*"
	}
	tmp, err := os.CreateTemp(parent, prefix)
	if err != nil {
		return 0, "", err
	}
	tmpPath := tmp.Name()
	committed := false
	defer func() {
		_ = tmp.Close()
		if !committed {
			_ = os.Remove(tmpPath)
		}
	}()

	src := r
	if opts.MaxBytes > 0 {
		src = io.LimitReader(r, opts.MaxBytes+1)
	}
	hasher := sha256.New()
	written, copyErr := io.Copy(io.MultiWriter(tmp, hasher), src)
	if copyErr != nil {
		return 0, "", ErrStreamInterrupted
	}
	if opts.MaxBytes > 0 && written > opts.MaxBytes {
		return 0, "", ErrTooLarge
	}
	actualSHA := hex.EncodeToString(hasher.Sum(nil))
	if opts.ExpectedSHA != "" && actualSHA != strings.ToLower(opts.ExpectedSHA) {
		return 0, actualSHA, ErrChecksumMismatch
	}
	if err := tmp.Close(); err != nil {
		return 0, actualSHA, err
	}
	if opts.Perm != 0 {
		if err := os.Chmod(tmpPath, opts.Perm); err != nil {
			return 0, actualSHA, err
		}
	}
	if err := os.Rename(tmpPath, opts.TargetPath); err != nil {
		return 0, actualSHA, err
	}
	committed = true
	return written, actualSHA, nil
}
