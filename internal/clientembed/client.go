package clientembed

import (
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"

	"devd/internal/auth"
)

type shaEntry struct {
	modNs int64
	size  int64
	sha   string
}

var (
	clientMu sync.Mutex
	shaCache = map[string]shaEntry{}
)

func candidateDirs() []string {
	var dirs []string
	if exe, err := os.Executable(); err == nil {
		if realExe, rerr := filepath.EvalSymlinks(exe); rerr == nil {
			exe = realExe
		}
		dirs = append(dirs, filepath.Dir(exe))
	}
	dirs = append(dirs, "bin")
	return dirs
}

func targetBinaryNames(targetOS, targetArch string) []string {
	ext := ""
	if targetOS == "windows" {
		ext = ".exe"
	}
	var names []string
	if targetOS != "" && targetArch != "" {
		names = append(names, fmt.Sprintf("devctl-%s-%s%s", targetOS, targetArch, ext))
		if targetOS == runtime.GOOS && targetArch == runtime.GOARCH {
			names = append(names, "devctl"+ext)
		}
		return names
	}
	names = append(names, "devctl-linux-"+runtime.GOARCH, "devctl-linux-amd64")
	if runtime.GOOS != "windows" {
		names = append(names, "devctl")
	} else {
		names = append(names, "devctl.exe")
	}
	return names
}

var errInvalidTarget = errors.New("invalid client os/arch target")

func isSafeTargetToken(tok string) bool {
	if tok == "" {
		return true
	}
	if len(tok) > 16 {
		return false
	}
	for i := 0; i < len(tok); i++ {
		c := tok[i]
		if !((c >= 'a' && c <= 'z') || (c >= '0' && c <= '9')) {
			return false
		}
	}
	return true
}

func isUsableBinary(path string) bool {
	info, err := os.Stat(path)
	return err == nil && !info.IsDir() && info.Size() > 0
}

func findBinaryInDirs(names, dirs []string) string {
	for _, name := range names {
		if filepath.Base(name) != name {
			continue
		}
		for _, dir := range dirs {
			cand := filepath.Join(dir, name)
			if isUsableBinary(cand) {
				return cand
			}
		}
	}
	return ""
}

func ResolveClientBinaryForTarget(targetOS, targetArch string) (string, error) {
	tOS := strings.ToLower(strings.TrimSpace(targetOS))
	tArch := strings.ToLower(strings.TrimSpace(targetArch))
	if !isSafeTargetToken(tOS) || !isSafeTargetToken(tArch) {
		return "", errInvalidTarget
	}
	if envBin := strings.TrimSpace(os.Getenv("DEVD_CLIENT_BIN")); envBin != "" && isUsableBinary(envBin) {
		return envBin, nil
	}
	if found := findBinaryInDirs(targetBinaryNames(tOS, tArch), candidateDirs()); found != "" {
		return found, nil
	}
	return "", fmt.Errorf("%w: compiled devctl client binary not found for %s/%s", os.ErrNotExist, cmpStr(tOS, "default"), cmpStr(tArch, "default"))
}

func cmpStr(a, fallback string) string {
	if a != "" {
		return a
	}
	return fallback
}

func CurrentClientSHA256() (string, string, int64, error) {
	return ClientSHA256ForTarget("linux", "amd64")
}

func ClientSHA256ForTarget(targetOS, targetArch string) (string, string, int64, error) {
	binPath, err := ResolveClientBinaryForTarget(targetOS, targetArch)
	if err != nil {
		return "", "", 0, err
	}
	info, err := os.Stat(binPath)
	if err != nil {
		return "", "", 0, err
	}
	modNs, sz := info.ModTime().UnixNano(), info.Size()

	clientMu.Lock()
	if cur, ok := shaCache[binPath]; ok && cur.modNs == modNs && cur.size == sz && cur.sha != "" {
		clientMu.Unlock()
		return binPath, cur.sha, sz, nil
	}
	clientMu.Unlock()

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

	clientMu.Lock()
	shaCache[binPath] = shaEntry{modNs: modNs, size: sz, sha: sumHex}
	clientMu.Unlock()
	return binPath, sumHex, sz, nil
}

func HandleClient(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	binPath, sumHex, sz, err := ClientSHA256ForTarget(q.Get("os"), q.Get("arch"))
	if err != nil {
		if errors.Is(err, errInvalidTarget) {
			auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", err.Error())
			return
		}
		if errors.Is(err, os.ErrNotExist) {
			auth.WriteError(w, http.StatusNotFound, "ERR_NOT_FOUND", err.Error())
			return
		}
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
		if gzw, gerr := gzip.NewWriterLevel(w, 3); gerr == nil {
			_, _ = io.Copy(gzw, f)
			_ = gzw.Close()
			return
		}
	}
	w.Header().Set("Content-Length", strconv.FormatInt(sz, 10))
	w.WriteHeader(http.StatusOK)
	_, _ = io.Copy(w, f)
}
