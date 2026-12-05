package artifacts

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"

	"devd/internal/auth"
	"devd/internal/pathguard"
)

const (
	MaxStatBatchPaths = 2000
	MaxStatHashBytes  = 64 << 20
)

type StatEntry struct {
	Path        string `json:"path"`
	Exists      bool   `json:"exists"`
	Type        string `json:"type,omitempty"`
	Size        int64  `json:"size,omitempty"`
	Mode        string `json:"mode,omitempty"`
	MtimeUnixNs int64  `json:"mtime_unix_ns,omitempty"`
	SHA256      string `json:"sha256,omitempty"`
}

func (h *Handler) HandleStat(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Paths []string `json:"paths"`
	}
	if err := json.NewDecoder(io.LimitReader(r.Body, 4<<20)).Decode(&req); err != nil {
		auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", "invalid JSON request body")
		return
	}
	if len(req.Paths) == 0 || len(req.Paths) > MaxStatBatchPaths {
		auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", "paths count must be between 1 and 2000")
		return
	}
	entries := make([]StatEntry, 0, len(req.Paths))
	for _, rawPath := range req.Paths {
		canon, err := h.guard.ResolveRead(rawPath)
		if err != nil {
			writeGuardError(w, err)
			return
		}
		entry, err := statSinglePath(rawPath, canon)
		if err != nil {
			auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
			return
		}
		entries = append(entries, entry)
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(map[string]any{
		"ok":      true,
		"entries": entries,
	})
}

func statSinglePath(rawPath, canon string) (StatEntry, error) {
	info, err := os.Stat(canon)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return StatEntry{Path: rawPath, Exists: false}, nil
		}
		return StatEntry{}, err
	}
	entry := StatEntry{
		Path:        rawPath,
		Exists:      true,
		Mode:        fmt.Sprintf("%04o", info.Mode().Perm()),
		MtimeUnixNs: info.ModTime().UnixNano(),
	}
	if info.IsDir() {
		entry.Type = "directory"
		return entry, nil
	}
	entry.Type = "file"
	entry.Size = info.Size()
	if info.Mode().IsRegular() && info.Size() <= MaxStatHashBytes {
		sum, err := hashFileSHA256(canon)
		if err != nil {
			return StatEntry{}, err
		}
		entry.SHA256 = sum
	}
	return entry, nil
}

func hashFileSHA256(path string) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	if _, err := io.Copy(h, f); err != nil {
		return "", err
	}
	return hex.EncodeToString(h.Sum(nil)), nil
}

var errDeleteConflict = errors.New("target path is a directory or special file")

func (h *Handler) HandleDelete(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Paths []string `json:"paths"`
	}
	if err := json.NewDecoder(io.LimitReader(r.Body, 4<<20)).Decode(&req); err != nil || len(req.Paths) == 0 || len(req.Paths) > MaxStatBatchPaths {
		auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", "paths must be 1..2000 entries")
		return
	}
	targets, err := collectDeletableTargets(h.guard, req.Paths)
	if err != nil {
		if errors.Is(err, errDeleteConflict) {
			auth.WriteError(w, http.StatusConflict, "ERR_CONFLICT", err.Error())
		} else {
			writeGuardError(w, err)
		}
		return
	}
	deleted, err := removeValidatedTargets(targets)
	if err != nil {
		auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "deleted": deleted})
}

func collectDeletableTargets(guard *pathguard.Guard, rawPaths []string) ([]string, error) {
	targets := make([]string, 0, len(rawPaths))
	for _, rawPath := range rawPaths {
		canon, err := resolveDeleteTarget(guard, rawPath)
		if err != nil {
			return nil, err
		}
		info, err := os.Lstat(canon)
		if errors.Is(err, os.ErrNotExist) {
			continue
		}
		if err != nil {
			return nil, err
		}
		if info.IsDir() || (!info.Mode().IsRegular() && info.Mode()&os.ModeSymlink == 0) {
			return nil, errDeleteConflict
		}
		targets = append(targets, canon)
	}
	return targets, nil
}

func resolveDeleteTarget(guard *pathguard.Guard, rawPath string) (string, error) {
	canon, err := guard.ResolveWrite(rawPath)
	if err != nil {
		return "", err
	}
	p := strings.TrimSpace(rawPath)
	if p == "~" {
		p = guard.HomeDir()
	} else if strings.HasPrefix(p, "~/") {
		p = filepath.Join(guard.HomeDir(), p[2:])
	} else if !filepath.IsAbs(p) {
		p = filepath.Join(guard.HomeDir(), p)
	}
	expanded := filepath.Clean(p)
	if expanded == canon {
		return canon, nil
	}
	parentCanon, err := guard.ResolveWrite(filepath.Dir(expanded))
	if err != nil {
		return canon, nil
	}
	leaf := filepath.Join(parentCanon, filepath.Base(expanded))
	if info, lerr := os.Lstat(leaf); lerr == nil && info.Mode()&os.ModeSymlink != 0 {
		return leaf, nil
	}
	return canon, nil
}

func removeValidatedTargets(targets []string) (int, error) {
	deleted := 0
	for _, canon := range targets {
		if err := os.Remove(canon); err != nil && !errors.Is(err, os.ErrNotExist) {
			return deleted, err
		} else if err == nil {
			deleted++
		}
	}
	return deleted, nil
}
