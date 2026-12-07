package artifacts

import (
	"archive/tar"
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"strings"

	"devd/internal/auth"
	"devd/internal/pathguard"
)

var defaultExcludedArchiveNames = map[string]bool{
	".git":         true,
	"node_modules": true,
	"__pycache__":  true,
	".venv":        true,
	"target":       true,
}

func (h *Handler) putTarGzArchive(w http.ResponseWriter, body io.Reader, opts putOptions) {
	tmpArchive, written, status, code, msg := stageVerifiedArchive(body, opts.expectedSHA)
	if status != 0 {
		auth.WriteError(w, status, code, msg)
		return
	}
	defer os.Remove(tmpArchive)

	if err := os.MkdirAll(opts.canon, 0o755); err != nil {
		auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
		return
	}
	filesWritten, err := extractTarGzSafe(tmpArchive, opts.canon, h.guard)
	if err != nil {
		writeArchiveError(w, err)
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(map[string]any{
		"ok":            true,
		"path":          opts.canon,
		"format":        "tar.gz",
		"bytes":         written,
		"sha256":        opts.expectedSHA,
		"files_written": filesWritten,
	})
}

func stageVerifiedArchive(body io.Reader, expectedSHA string) (string, int64, int, string, string) {
	tmpFile, err := os.CreateTemp("", "devd-archive-*.tar.gz")
	if err != nil {
		return "", 0, http.StatusInternalServerError, "ERR_INTERNAL", err.Error()
	}
	tmpPath := tmpFile.Name()
	ok := false
	defer func() {
		_ = tmpFile.Close()
		if !ok {
			_ = os.Remove(tmpPath)
		}
	}()

	hasher := sha256.New()
	written, copyErr := io.Copy(io.MultiWriter(tmpFile, hasher), io.LimitReader(body, MaxUploadBytes+1))
	if copyErr != nil {
		return "", 0, http.StatusUnprocessableEntity, "ERR_CHECKSUM_MISMATCH", "archive stream interrupted"
	}
	if written > MaxUploadBytes {
		return "", 0, http.StatusRequestEntityTooLarge, "ERR_PAYLOAD_TOO_LARGE", "archive exceeds 2 GiB limit"
	}
	if hex.EncodeToString(hasher.Sum(nil)) != expectedSHA {
		return "", 0, http.StatusUnprocessableEntity, "ERR_CHECKSUM_MISMATCH", "archive sha256 mismatch"
	}
	ok = true
	return tmpPath, written, 0, "", ""
}

var (
	errUnsupportedTarEntry = errors.New("unsupported tar entry type")
	errArchiveTooLarge     = errors.New("archive exceeds upload size limit")
)

func extractTarGzSafe(archivePath, baseCanon string, guard *pathguard.Guard) (int, error) {
	f, err := os.Open(archivePath)
	if err != nil {
		return 0, err
	}
	defer f.Close()
	gz, err := gzip.NewReader(f)
	if err != nil {
		return 0, errUnsupportedTarEntry
	}
	defer gz.Close()

	tr := tar.NewReader(gz)
	count := 0
	remaining := int64(MaxUploadBytes)
	for {
		hdr, err := tr.Next()
		if errors.Is(err, io.EOF) {
			return count, nil
		}
		if err != nil {
			return count, errUnsupportedTarEntry
		}
		if hdr.Name == "." || hdr.Name == "./" {
			continue
		}
		written, err := extractSingleEntry(tr, hdr, baseCanon, guard, &remaining)
		if err != nil {
			return count, err
		}
		count += written
	}
}

func extractSingleEntry(tr *tar.Reader, hdr *tar.Header, baseCanon string, guard *pathguard.Guard, remaining *int64) (int, error) {
	dst, err := guard.ResolveWithinTarget(baseCanon, hdr.Name)
	if err != nil {
		return 0, err
	}
	switch hdr.Typeflag {
	case tar.TypeDir:
		perm := os.FileMode(hdr.Mode)&0o777 | 0o700
		return 0, os.MkdirAll(dst, perm)
	case tar.TypeReg, tar.TypeRegA:
		return 1, writeTarRegularFile(tr, dst, os.FileMode(hdr.Mode)&0o777, remaining)
	case tar.TypeSymlink:
		return 0, writeTarSymlink(hdr, dst, baseCanon, guard)
	default:
		return 0, errUnsupportedTarEntry
	}
}

func writeTarRegularFile(r io.Reader, dst string, perm os.FileMode, remaining *int64) error {
	if perm == 0 {
		perm = 0o644
	}
	parent := filepath.Dir(dst)
	if err := os.MkdirAll(parent, 0o755); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(parent, ".devd-tmp-*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	committed := false
	defer func() {
		_ = tmp.Close()
		if !committed {
			_ = os.Remove(tmpName)
		}
	}()
	n, err := io.Copy(tmp, io.LimitReader(r, *remaining+1))
	if err != nil {
		return err
	}
	if n > *remaining {
		return errArchiveTooLarge
	}
	*remaining -= n
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Chmod(tmpName, perm); err != nil {
		return err
	}
	if err := os.Rename(tmpName, dst); err != nil {
		return err
	}
	committed = true
	return nil
}

func writeTarSymlink(hdr *tar.Header, dst, baseCanon string, guard *pathguard.Guard) error {
	if filepath.IsAbs(hdr.Linkname) {
		return pathguard.ErrOutsideRoot
	}
	relDir, err := filepath.Rel(baseCanon, filepath.Dir(dst))
	if err != nil {
		return pathguard.ErrOutsideRoot
	}
	relTarget := filepath.Join(relDir, hdr.Linkname)
	if _, err := guard.ResolveWithinTarget(baseCanon, relTarget); err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
		return err
	}
	_ = os.Remove(dst)
	return os.Symlink(hdr.Linkname, dst)
}

func writeArchiveError(w http.ResponseWriter, err error) {
	if errors.Is(err, pathguard.ErrOutsideRoot) || errors.Is(err, pathguard.ErrProtectedPath) {
		writeGuardError(w, err)
		return
	}
	if errors.Is(err, errArchiveTooLarge) {
		auth.WriteError(w, http.StatusRequestEntityTooLarge, "ERR_PAYLOAD_TOO_LARGE", err.Error())
		return
	}
	if errors.Is(err, errUnsupportedTarEntry) {
		auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", err.Error())
		return
	}
	auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
}

func shouldSkipArchiveEntry(d fs.DirEntry, includeAll bool) (bool, error) {
	if includeAll || !defaultExcludedArchiveNames[d.Name()] {
		return false, nil
	}
	if d.IsDir() {
		return true, filepath.SkipDir
	}
	return true, nil
}

func serveTarGzDirectory(w http.ResponseWriter, baseCanon string, includeAll bool) {
	w.Header().Set("Content-Type", "application/gzip")
	w.Header().Set("X-Artifact-Type", "directory")
	w.WriteHeader(http.StatusOK)

	gz := gzip.NewWriter(w)
	defer gz.Close()
	tw := tar.NewWriter(gz)
	defer tw.Close()

	_ = filepath.WalkDir(baseCanon, func(path string, d fs.DirEntry, walkErr error) error {
		if walkErr != nil || path == baseCanon {
			return walkErr
		}
		if skip, skipErr := shouldSkipArchiveEntry(d, includeAll); skip {
			return skipErr
		}
		return appendTarEntry(tw, baseCanon, path, d)
	})
}

func appendTarEntry(tw *tar.Writer, baseCanon, path string, d fs.DirEntry) error {
	info, err := d.Info()
	if err != nil {
		return err
	}
	rel, err := filepath.Rel(baseCanon, path)
	if err != nil {
		return err
	}
	var linkTarget string
	if info.Mode()&os.ModeSymlink != 0 {
		linkTarget, _ = os.Readlink(path)
	}
	hdr, err := tar.FileInfoHeader(info, linkTarget)
	if err != nil {
		return err
	}
	hdr.Name = filepath.ToSlash(rel)
	if info.IsDir() && !strings.HasSuffix(hdr.Name, "/") {
		hdr.Name += "/"
	}
	if err := tw.WriteHeader(hdr); err != nil {
		return err
	}
	if !info.Mode().IsRegular() {
		return nil
	}
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	_, err = io.Copy(tw, f)
	return err
}
