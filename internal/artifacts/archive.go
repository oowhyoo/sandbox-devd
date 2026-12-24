package artifacts

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"

	"devd/internal/archiveio"
	"devd/internal/auth"
	"devd/internal/pathguard"
)

func (h *Handler) putTarGzArchive(w http.ResponseWriter, body io.Reader, opts putOptions) {
	tmpArchive, written, status, code, msg := stageVerifiedArchive(body, opts.expectedSHA)
	if status != 0 {
		auth.WriteError(w, status, code, msg)
		return
	}
	defer os.Remove(tmpArchive)

	if err := os.MkdirAll(opts.canon, 0o755); err != nil {
		writeMkdirError(w, err)
		return
	}
	f, err := os.Open(tmpArchive)
	if err != nil {
		auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
		return
	}
	defer f.Close()

	filesWritten, err := archiveio.ExtractTarGzSafe(f, opts.canon, MaxUploadBytes, h.guard.ResolveWithinTarget)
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

func writeArchiveError(w http.ResponseWriter, err error) {
	if errors.Is(err, pathguard.ErrOutsideRoot) || errors.Is(err, pathguard.ErrProtectedPath) {
		writeGuardError(w, err)
		return
	}
	if errors.Is(err, archiveio.ErrPathEscapesRoot) {
		auth.WriteError(w, http.StatusForbidden, "ERR_PATH_OUTSIDE_ROOT", err.Error())
		return
	}
	if errors.Is(err, archiveio.ErrTooLarge) {
		auth.WriteError(w, http.StatusRequestEntityTooLarge, "ERR_PAYLOAD_TOO_LARGE", err.Error())
		return
	}
	if errors.Is(err, archiveio.ErrUnsupportedTarEntry) {
		auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", err.Error())
		return
	}
	if errors.Is(err, os.ErrPermission) {
		auth.WriteError(w, http.StatusForbidden, "ERR_PERMISSION_DENIED", err.Error())
		return
	}
	auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
}

func serveTarGzDirectory(w http.ResponseWriter, baseCanon string, includeAll bool) {
	w.Header().Set("Content-Type", "application/gzip")
	w.Header().Set("X-Artifact-Type", "directory")
	w.WriteHeader(http.StatusOK)
	_ = archiveio.PackTarGzDir(w, baseCanon, includeAll)
}
