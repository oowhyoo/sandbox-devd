package main

import (
	"archive/tar"
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

func parsePullArgs(args []string) ([]string, string, bool, error) {
	includeAll := false
	var pos []string
	for _, a := range args {
		if a == "--include-all" {
			includeAll = true
		} else if strings.HasPrefix(a, "-") {
			return nil, "", false, fmt.Errorf("unknown option %q", a)
		} else {
			pos = append(pos, a)
		}
	}
	if len(pos) < 2 {
		return nil, "", false, errors.New("usage: devctl pull [--include-all] <remote_path>... <local_path>")
	}
	remotes := make([]string, len(pos)-1)
	for i := 0; i < len(pos)-1; i++ {
		remotes[i] = normalizeRemotePath(pos[i])
	}
	return remotes, pos[len(pos)-1], includeAll, nil
}

func cmdPull(args []string) int {
	remotes, localTarget, includeAll, err := parsePullArgs(args)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 2
	}
	if err := ensurePoolDaemon(); err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	if len(remotes) == 1 {
		return pullOneArtifact(remotes[0], localTarget, includeAll)
	}
	if err := os.MkdirAll(localTarget, 0o755); err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	for _, r := range remotes {
		dst := filepath.Join(localTarget, filepath.Base(r))
		if code := pullOneArtifact(r, dst, includeAll); code != 0 {
			return code
		}
	}
	return 0
}

func pullOneArtifact(remotePath, localPath string, includeAll bool) int {
	q := url.Values{}
	q.Set("path", remotePath)
	if includeAll {
		q.Set("include_all", "true")
	}
	req, err := http.NewRequest(http.MethodGet, "http://unix/v1/artifacts?"+q.Encode(), nil)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	req.Header.Set("Accept-Encoding", "gzip")
	resp, err := newUnixPoolClient(240 * time.Second).Do(req)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		errBody, _ := io.ReadAll(resp.Body)
		fmt.Fprintf(os.Stderr, "devctl pull: HTTP %d: %s\n", resp.StatusCode, string(errBody))
		return 1
	}
	if resp.Header.Get("X-Artifact-Type") == "directory" {
		return extractPulledDirectory(resp.Body, localPath)
	}
	return savePulledFile(resp, localPath)
}

func savePulledFile(resp *http.Response, localPath string) int {
	var body io.Reader = resp.Body
	if strings.EqualFold(resp.Header.Get("Content-Encoding"), "gzip") {
		gz, err := gzip.NewReader(resp.Body)
		if err != nil {
			fmt.Fprintf(os.Stderr, "devctl pull: invalid gzip stream: %v\n", err)
			return 1
		}
		defer gz.Close()
		body = gz
	}
	parent := filepath.Dir(localPath)
	existedParent := true
	if _, err := os.Stat(parent); os.IsNotExist(err) {
		existedParent = false
	}
	if err := os.MkdirAll(parent, 0o755); err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	return commitPulledTempFile(body, resp.Header, localPath, parent, existedParent)
}

func commitPulledTempFile(body io.Reader, hdr http.Header, localPath, parent string, existedParent bool) int {
	tmpFile, err := os.CreateTemp(parent, ".devctl-tmp-*")
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	tmpName := tmpFile.Name()
	committed := false
	defer func() {
		_ = tmpFile.Close()
		if !committed {
			_ = os.Remove(tmpName)
			if !existedParent {
				_ = os.Remove(parent)
			}
		}
	}()
	h := sha256.New()
	if _, err := io.Copy(io.MultiWriter(tmpFile, h), body); err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: read failed: %v\n", err)
		return 1
	}
	gotSHA := hex.EncodeToString(h.Sum(nil))
	wantSHA := strings.ToLower(strings.TrimSpace(hdr.Get("X-Content-Sha256")))
	if wantSHA != "" && gotSHA != wantSHA {
		fmt.Fprintln(os.Stderr, "devctl pull: sha256 verification failed")
		return 1
	}
	_ = tmpFile.Close()
	applyPulledMode(tmpName, hdr.Get("X-Artifact-Mode"))
	if err := os.Rename(tmpName, localPath); err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	committed = true
	fmt.Printf("pulled %s sha256=%s\n", localPath, gotSHA)
	return 0
}

func applyPulledMode(path, modeStr string) {
	if modeStr == "" {
		return
	}
	if parsed, err := strconv.ParseUint(modeStr, 8, 32); err == nil {
		_ = os.Chmod(path, os.FileMode(parsed))
	}
}

func extractPulledDirectory(body io.Reader, localDir string) int {
	gz, err := gzip.NewReader(body)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: invalid tar.gz: %v\n", err)
		return 1
	}
	defer gz.Close()
	if err := os.MkdirAll(localDir, 0o755); err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	rootCanon, err := filepath.EvalSymlinks(localDir)
	if err != nil {
		rootCanon, _ = filepath.Abs(localDir)
	}
	tr := tar.NewReader(gz)
	for {
		hdr, err := tr.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			fmt.Fprintf(os.Stderr, "devctl pull: tar error: %v\n", err)
			return 1
		}
		if err := unpackTarMemberSafe(tr, hdr, rootCanon); err != nil {
			fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
			return 1
		}
	}
	fmt.Printf("pulled directory %s\n", localDir)
	return 0
}

func resolveWithinRoot(rootCanon, relPath string) (string, error) {
	cleanRel := filepath.Clean(filepath.FromSlash(relPath))
	if cleanRel == "." {
		return rootCanon, nil
	}
	if filepath.IsAbs(cleanRel) || cleanRel == ".." || strings.HasPrefix(cleanRel, ".."+string(filepath.Separator)) {
		return "", fmt.Errorf("unsafe archive path %q", relPath)
	}
	cand := filepath.Join(rootCanon, cleanRel)
	parent := filepath.Dir(cand)
	canonParent := resolveDeepestExisting(parent)
	if canonParent != rootCanon && !strings.HasPrefix(canonParent, rootCanon+string(filepath.Separator)) {
		return "", fmt.Errorf("unsafe archive target %q", relPath)
	}
	return filepath.Join(canonParent, filepath.Base(cand)), nil
}

func resolveDeepestExisting(p string) string {
	if resolved, err := filepath.EvalSymlinks(p); err == nil {
		return resolved
	}
	parent := filepath.Dir(p)
	if parent == p {
		return p
	}
	return filepath.Join(resolveDeepestExisting(parent), filepath.Base(p))
}

func unpackTarMemberSafe(tr *tar.Reader, hdr *tar.Header, rootCanon string) error {
	if filepath.Clean(filepath.FromSlash(hdr.Name)) == "." {
		return nil
	}
	dst, err := resolveWithinRoot(rootCanon, hdr.Name)
	if err != nil {
		return err
	}
	switch hdr.Typeflag {
	case tar.TypeDir:
		return os.MkdirAll(dst, os.FileMode(hdr.Mode)&0o777|0o700)
	case tar.TypeReg, tar.TypeRegA:
		return writeUnpackedFile(tr, dst, os.FileMode(hdr.Mode)&0o777)
	case tar.TypeSymlink:
		return writeUnpackedSymlink(hdr.Linkname, dst, rootCanon)
	default:
		return nil
	}
}

func writeUnpackedFile(r io.Reader, dst string, perm os.FileMode) error {
	if perm == 0 {
		perm = 0o644
	}
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
		return err
	}
	f, err := os.OpenFile(dst, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, perm)
	if err != nil {
		return err
	}
	_, copyErr := io.Copy(f, r)
	closeErr := f.Close()
	if copyErr != nil {
		return copyErr
	}
	_ = os.Chmod(dst, perm)
	return closeErr
}

func writeUnpackedSymlink(linkname, dst, rootCanon string) error {
	if filepath.IsAbs(linkname) {
		return fmt.Errorf("unsafe absolute symlink %q", linkname)
	}
	parentCanon := resolveDeepestExisting(filepath.Dir(dst))
	target := filepath.Clean(filepath.Join(parentCanon, linkname))
	if target != rootCanon && !strings.HasPrefix(target, rootCanon+string(filepath.Separator)) {
		return fmt.Errorf("unsafe symlink escape %q", linkname)
	}
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
		return err
	}
	_ = os.Remove(dst)
	return os.Symlink(linkname, dst)
}
