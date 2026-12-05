package clientembed

import (
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"

	"devd/internal/auth"
)

var (
	clientMu   sync.Mutex
	cachedPath string
	cachedMod  int64
	cachedSize int64
	cachedSHA  string
)

func ResolveClientBinaryPath() (string, error) {
	var candidates []string
	if envBin := strings.TrimSpace(os.Getenv("DEVD_CLIENT_BIN")); envBin != "" {
		candidates = append(candidates, envBin)
	}
	if exe, err := os.Executable(); err == nil {
		if realExe, rerr := filepath.EvalSymlinks(exe); rerr == nil {
			exe = realExe
		}
		candidates = append(candidates, filepath.Join(filepath.Dir(exe), "devctl"))
	}
	candidates = append(candidates, filepath.Join("bin", "devctl"))
	for _, c := range candidates {
		info, err := os.Stat(c)
		if err == nil && !info.IsDir() && info.Size() > 0 {
			return c, nil
		}
	}
	return "", errors.New("compiled devctl client binary not found")
}

func CurrentClientSHA256() (string, string, int64, error) {
	binPath, err := ResolveClientBinaryPath()
	if err != nil {
		return "", "", 0, err
	}
	info, err := os.Stat(binPath)
	if err != nil {
		return "", "", 0, err
	}
	modNs := info.ModTime().UnixNano()
	sz := info.Size()

	clientMu.Lock()
	defer clientMu.Unlock()
	if cachedPath == binPath && cachedMod == modNs && cachedSize == sz && cachedSHA != "" {
		return binPath, cachedSHA, sz, nil
	}
	f, err := os.Open(binPath)
	if err != nil {
		return "", "", 0, err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", "", 0, err
	}
	sumHex := hex.EncodeToString(h.Sum(nil))
	cachedPath = binPath
	cachedMod = modNs
	cachedSize = sz
	cachedSHA = sumHex
	return binPath, sumHex, sz, nil
}

func HandleClient(w http.ResponseWriter, r *http.Request) {
	binPath, sumHex, sz, err := CurrentClientSHA256()
	if err != nil {
		auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
		return
	}
	f, err := os.Open(binPath)
	if err != nil {
		auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
		return
	}
	defer f.Close()

	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("X-Devctl-Version", ServerVersion)
	w.Header().Set("X-Content-Sha256", sumHex)
	if strings.Contains(strings.ToLower(r.Header.Get("Accept-Encoding")), "gzip") {
		w.Header().Set("Content-Encoding", "gzip")
		w.Header().Set("Vary", "Accept-Encoding")
		w.WriteHeader(http.StatusOK)
		gzw, gerr := gzip.NewWriterLevel(w, 3)
		if gerr != nil {
			_, _ = io.Copy(w, f)
			return
		}
		_, _ = io.Copy(gzw, f)
		_ = gzw.Close()
		return
	}
	w.Header().Set("Content-Length", strconv.FormatInt(sz, 10))
	w.WriteHeader(http.StatusOK)
	_, _ = io.Copy(w, f)
}
