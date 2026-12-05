package artifacts

import (
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"

	"devd/internal/auth"
	"devd/internal/pathguard"
)

const (
	MaxUploadBytes          int64 = 2 << 30
	MaxPrehashDownloadBytes int64 = 128 << 20
	MinGzipBytes            int64 = 4096
)

var precompressedExts = map[string]bool{
	".gz": true, ".tgz": true, ".zip": true, ".zst": true, ".bz2": true,
	".xz": true, ".7z": true, ".br": true, ".png": true, ".jpg": true,
	".jpeg": true, ".webp": true, ".gif": true, ".mp4": true, ".mkv": true,
	".mp3": true, ".flac": true, ".pdf": true, ".woff2": true,
}

type Handler struct {
	guard *pathguard.Guard
}

type putOptions struct {
	canon       string
	expectedSHA string
	modeStr     string
	mkdirs      bool
}

func NewHandler(guard *pathguard.Guard) *Handler {
	return &Handler{guard: guard}
}

func (h *Handler) HandlePut(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	rawPath := q.Get("path")
	if strings.TrimSpace(rawPath) == "" {
		auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", "query parameter 'path' is required")
		return
	}
	expectedSHA, ok := parseSHA256Header(r.Header.Get("X-Content-Sha256"))
	if !ok {
		auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", "valid 64-char hex X-Content-Sha256 header is required")
		return
	}
	canon, err := h.guard.ResolveWrite(rawPath)
	if err != nil {
		writeGuardError(w, err)
		return
	}
	format := q.Get("format")
	opts := putOptions{
		canon:       canon,
		expectedSHA: expectedSHA,
		modeStr:     q.Get("mode"),
		mkdirs:      q.Get("mkdirs") != "false",
	}
	switch format {
	case "", "raw":
		h.handlePutRaw(w, r, opts)
	case "tar.gz":
		h.putTarGzArchive(w, r.Body, opts)
	default:
		auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", "unsupported artifact format")
	}
}

func (h *Handler) handlePutRaw(w http.ResponseWriter, r *http.Request, opts putOptions) {
	body := io.Reader(r.Body)
	enc := strings.ToLower(strings.TrimSpace(r.Header.Get("Content-Encoding")))
	if enc == "gzip" {
		gzr, err := gzip.NewReader(r.Body)
		if err != nil {
			auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", "invalid gzip request body")
			return
		}
		defer gzr.Close()
		body = gzr
	} else if enc != "" && enc != "identity" {
		auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", "unsupported Content-Encoding")
		return
	}
	putRawFile(w, body, opts)
}

func putRawFile(w http.ResponseWriter, body io.Reader, opts putOptions) {
	perm, status, code, msg := resolveTargetFilePerm(opts.canon, opts.modeStr)
	if status != 0 {
		auth.WriteError(w, status, code, msg)
		return
	}
	parent := filepath.Dir(opts.canon)
	if opts.mkdirs {
		if err := os.MkdirAll(parent, 0o755); err != nil {
			auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
			return
		}
	}
	written, status, code, msg := stageAndAtomicReplace(body, parent, opts, perm)
	if status != 0 {
		auth.WriteError(w, status, code, msg)
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(map[string]any{
		"ok":            true,
		"path":          opts.canon,
		"format":        "raw",
		"bytes":         written,
		"sha256":        opts.expectedSHA,
		"files_written": 1,
	})
}

func resolveTargetFilePerm(canon, modeStr string) (os.FileMode, int, string, string) {
	info, statErr := os.Stat(canon)
	if statErr == nil && info.IsDir() {
		return 0, http.StatusConflict, "ERR_CONFLICT", "target path is an existing directory"
	}
	if modeStr != "" {
		parsed, err := strconv.ParseUint(modeStr, 8, 32)
		if err != nil || parsed > 0o7777 {
			return 0, http.StatusBadRequest, "ERR_INVALID_SPEC", "invalid octal mode parameter"
		}
		return os.FileMode(parsed), 0, "", ""
	}
	if statErr == nil {
		return info.Mode().Perm(), 0, "", ""
	}
	return 0o644, 0, "", ""
}

func stageAndAtomicReplace(body io.Reader, parent string, opts putOptions, perm os.FileMode) (int64, int, string, string) {
	tmpFile, err := os.CreateTemp(parent, ".devd-tmp-*")
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return 0, http.StatusNotFound, "ERR_NOT_FOUND", "parent directory does not exist"
		}
		return 0, http.StatusInternalServerError, "ERR_INTERNAL", err.Error()
	}
	tmpPath := tmpFile.Name()
	committed := false
	defer func() {
		_ = tmpFile.Close()
		if !committed {
			_ = os.Remove(tmpPath)
		}
	}()

	hasher := sha256.New()
	limited := io.LimitReader(body, MaxUploadBytes+1)
	written, copyErr := io.Copy(io.MultiWriter(tmpFile, hasher), limited)
	if copyErr != nil {
		return 0, http.StatusUnprocessableEntity, "ERR_CHECKSUM_MISMATCH", "upload stream interrupted"
	}
	if written > MaxUploadBytes {
		return 0, http.StatusRequestEntityTooLarge, "ERR_PAYLOAD_TOO_LARGE", "artifact exceeds 2 GiB limit"
	}
	actualSHA := hex.EncodeToString(hasher.Sum(nil))
	if actualSHA != opts.expectedSHA {
		return 0, http.StatusUnprocessableEntity, "ERR_CHECKSUM_MISMATCH", "uploaded stream sha256 does not match X-Content-Sha256"
	}
	if err := tmpFile.Close(); err != nil {
		return 0, http.StatusInternalServerError, "ERR_INTERNAL", err.Error()
	}
	if err := os.Chmod(tmpPath, perm); err != nil {
		return 0, http.StatusInternalServerError, "ERR_INTERNAL", err.Error()
	}
	if err := os.Rename(tmpPath, opts.canon); err != nil {
		return 0, http.StatusInternalServerError, "ERR_INTERNAL", err.Error()
	}
	committed = true
	return written, 0, "", ""
}

func (h *Handler) HandleGet(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	rawPath := q.Get("path")
	if strings.TrimSpace(rawPath) == "" {
		auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", "query parameter 'path' is required")
		return
	}
	canon, err := h.guard.ResolveRead(rawPath)
	if err != nil {
		writeGuardError(w, err)
		return
	}
	info, err := os.Stat(canon)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			auth.WriteError(w, http.StatusNotFound, "ERR_NOT_FOUND", "artifact not found")
			return
		}
		auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
		return
	}
	format := q.Get("format")
	if info.IsDir() {
		if format != "" && format != "tar.gz" {
			auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", "directory download format must be tar.gz")
			return
		}
		serveTarGzDirectory(w, canon, q.Get("include_all") == "true")
		return
	}
	if format != "" && format != "raw" {
		auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", "file download format must be raw")
		return
	}
	serveRawFile(w, r, canon, info)
}

func shouldGzipResponse(r *http.Request, path string, size int64) bool {
	if size < MinGzipBytes {
		return false
	}
	if !strings.Contains(strings.ToLower(r.Header.Get("Accept-Encoding")), "gzip") {
		return false
	}
	return !precompressedExts[strings.ToLower(filepath.Ext(path))]
}

func serveRawFile(w http.ResponseWriter, r *http.Request, canon string, info os.FileInfo) {
	f, err := os.Open(canon)
	if err != nil {
		auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
		return
	}
	defer f.Close()

	if info.Size() <= MaxPrehashDownloadBytes {
		hasher := sha256.New()
		if _, err := io.Copy(hasher, f); err == nil {
			w.Header().Set("X-Content-Sha256", hex.EncodeToString(hasher.Sum(nil)))
		}
		_, _ = f.Seek(0, io.SeekStart)
	}
	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("X-Artifact-Type", "file")
	w.Header().Set("X-Artifact-Mode", fmt.Sprintf("%04o", info.Mode().Perm()))
	w.Header().Set("X-Artifact-Size", strconv.FormatInt(info.Size(), 10))
	if shouldGzipResponse(r, canon, info.Size()) {
		w.Header().Set("Content-Encoding", "gzip")
		w.Header().Set("Vary", "Accept-Encoding")
		w.WriteHeader(http.StatusOK)
		gzw, err := gzip.NewWriterLevel(w, 3)
		if err != nil {
			_, _ = io.Copy(w, f)
			return
		}
		_, _ = io.Copy(gzw, f)
		_ = gzw.Close()
		return
	}
	w.Header().Set("Content-Length", strconv.FormatInt(info.Size(), 10))
	w.WriteHeader(http.StatusOK)
	_, _ = io.Copy(w, f)
}

func parseSHA256Header(val string) (string, bool) {
	s := strings.ToLower(strings.TrimSpace(val))
	if len(s) != 64 {
		return "", false
	}
	if _, err := hex.DecodeString(s); err != nil {
		return "", false
	}
	return s, true
}

func writeGuardError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, pathguard.ErrOutsideRoot):
		auth.WriteError(w, http.StatusForbidden, "ERR_PATH_OUTSIDE_ROOT", err.Error())
	case errors.Is(err, pathguard.ErrProtectedPath):
		auth.WriteError(w, http.StatusForbidden, "ERR_PROTECTED_PATH", err.Error())
	default:
		auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
	}
}
