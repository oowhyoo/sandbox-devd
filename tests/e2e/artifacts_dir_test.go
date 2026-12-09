package e2e_test

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func buildMaliciousTarGz(hdr *tar.Header, data []byte) ([]byte, string) {
	var buf bytes.Buffer
	gz := gzip.NewWriter(&buf)
	tw := tar.NewWriter(gz)
	hdr.Size = int64(len(data))
	_ = tw.WriteHeader(hdr)
	if len(data) > 0 {
		_, _ = tw.Write(data)
	}
	_ = tw.Close()
	_ = gz.Close()
	raw := buf.Bytes()
	sum := sha256.Sum256(raw)
	return raw, hex.EncodeToString(sum[:])
}

func TestDirectoryPushPullAndZipSlipDefense(t *testing.T) {
	env := setupArtifactEnv(t)

	// 1. Directory push & pull roundtrip preserving nested structure, hashes, and exec bits
	srcDir := filepath.Join(t.TempDir(), "src-tree")
	_ = os.MkdirAll(filepath.Join(srcDir, "bin"), 0o755)
	_ = os.MkdirAll(filepath.Join(srcDir, "pkg", "sub"), 0o755)
	scriptPath := filepath.Join(srcDir, "bin", "run.sh")
	codePath := filepath.Join(srcDir, "pkg", "sub", "app.go")
	_ = os.WriteFile(scriptPath, []byte("#!/bin/sh\necho hi\n"), 0o755)
	_ = os.Chmod(scriptPath, 0o755)
	_ = os.WriteFile(codePath, []byte("package sub\n"), 0o644)
	_ = os.Chmod(codePath, 0o644)

	_, stderr, code := env.execDevctl("push", srcDir, "~/workspace/proj")
	if code != 0 {
		t.Fatalf("directory push failed (%d): %s", code, stderr)
	}

	restoredDir := filepath.Join(t.TempDir(), "restored")
	_, stderr, code = env.execDevctl("pull", "~/workspace/proj", restoredDir)
	if code != 0 {
		t.Fatalf("directory pull failed (%d): %s", code, stderr)
	}

	rScript := filepath.Join(restoredDir, "bin", "run.sh")
	rCode := filepath.Join(restoredDir, "pkg", "sub", "app.go")
	sInfo, err := os.Stat(rScript)
	if err != nil || sInfo.Mode().Perm()&0o111 == 0 {
		t.Fatalf("expected executable script after pull, info=%v err=%v", sInfo, err)
	}
	cBytes, err := os.ReadFile(rCode)
	if err != nil || string(cBytes) != "package sub\n" {
		t.Fatalf("unexpected restored file content: %q (err=%v)", string(cBytes), err)
	}

	// 2. Malicious tar.gz entries (../ traversal, absolute path, symlink escape) rejected
	outsideTarget := filepath.Join(t.TempDir(), "pwned.txt")
	maliciousCases := []*tar.Header{
		{Name: "../../escape.txt", Mode: 0o644, Typeflag: tar.TypeReg},
		{Name: "/tmp/abs-escape.txt", Mode: 0o644, Typeflag: tar.TypeReg},
		{Name: "badlink", Linkname: outsideTarget, Mode: 0o777, Typeflag: tar.TypeSymlink},
	}
	for idx, hdr := range maliciousCases {
		archive, digest := buildMaliciousTarGz(hdr, []byte("bad"))
		u := env.baseURL + "/v1/artifacts?path=" + url.QueryEscape("~/workspace/untrusted") + "&format=tar.gz"
		req, _ := http.NewRequest(http.MethodPut, u, bytes.NewReader(archive))
		req.Header.Set("Authorization", "Bearer "+env.token)
		req.Header.Set("X-Content-Sha256", digest)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("case %d PUT: %v", idx, err)
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusForbidden && resp.StatusCode != http.StatusBadRequest {
			t.Fatalf("case %d: expected 403 or 400, got %d %s", idx, resp.StatusCode, string(body))
		}
	}
}

func TestFilteredDirectoryPull(t *testing.T) {
	env := setupArtifactEnv(t)
	projDir := filepath.Join(env.homeDir, "filter-proj")
	files := []string{"src/main.rs", ".git/HEAD", "node_modules/pkg/index.js", "__pycache__/mod.pyc", ".venv/pyvenv.cfg", "target/debug/app"}
	for _, rel := range files {
		full := filepath.Join(projDir, filepath.FromSlash(rel))
		_ = os.MkdirAll(filepath.Dir(full), 0o755)
		_ = os.WriteFile(full, []byte(rel), 0o644)
	}
	fetchNames := func(query string) map[string]bool {
		req, _ := http.NewRequest(http.MethodGet, env.baseURL+"/v1/artifacts?path="+url.QueryEscape("~/filter-proj")+query, nil)
		req.Header.Set("Authorization", "Bearer "+env.token)
		resp, err := http.DefaultClient.Do(req)
		if err != nil || resp.StatusCode != http.StatusOK {
			t.Fatalf("GET archive (%s): err=%v", query, err)
		}
		defer resp.Body.Close()
		gz, _ := gzip.NewReader(resp.Body)
		defer gz.Close()
		tr, names := tar.NewReader(gz), map[string]bool{}
		for {
			hdr, err := tr.Next()
			if errors.Is(err, io.EOF) {
				return names
			}
			names[strings.TrimSuffix(hdr.Name, "/")] = true
		}
	}
	defNames, allNames := fetchNames(""), fetchNames("&include_all=true")
	if !defNames["src/main.rs"] {
		t.Fatalf("missing src/main.rs in default archive: %v", defNames)
	}
	for _, ex := range files[1:] {
		if defNames[ex] || !allNames[ex] {
			t.Fatalf("filter mismatch on %s (def=%v all=%v)", ex, defNames[ex], allNames[ex])
		}
	}
}

func TestSymmetricDirectoryPushFiltering(t *testing.T) {
	env := setupArtifactEnv(t)
	srcDir := filepath.Join(t.TempDir(), "push-filter-src")
	files := []string{"src/app.go", ".git/HEAD", "node_modules/dep/index.js", "__pycache__/a.pyc", ".venv/pyvenv.cfg", "target/out"}
	for _, rel := range files {
		full := filepath.Join(srcDir, filepath.FromSlash(rel))
		_ = os.MkdirAll(filepath.Dir(full), 0o755)
		_ = os.WriteFile(full, []byte(rel), 0o644)
	}

	if _, stderr, code := env.execDevctl("push", srcDir, "~/workspace/push-default"); code != 0 {
		t.Fatalf("default directory push failed (%d): %s", code, stderr)
	}
	defRoot := filepath.Join(env.homeDir, "workspace", "push-default")
	if _, err := os.Stat(filepath.Join(defRoot, "src", "app.go")); err != nil {
		t.Fatalf("expected src/app.go in default push: %v", err)
	}
	for _, ex := range files[1:] {
		if _, err := os.Stat(filepath.Join(defRoot, filepath.FromSlash(ex))); !os.IsNotExist(err) {
			t.Fatalf("expected %s to be excluded from default push", ex)
		}
	}

	if _, stderr, code := env.execDevctl("push", "--include-all", srcDir, "~/workspace/push-all"); code != 0 {
		t.Fatalf("--include-all directory push failed (%d): %s", code, stderr)
	}
	allRoot := filepath.Join(env.homeDir, "workspace", "push-all")
	for _, rel := range files {
		if _, err := os.Stat(filepath.Join(allRoot, filepath.FromSlash(rel))); err != nil {
			t.Fatalf("expected %s with --include-all push: %v", rel, err)
		}
	}
}

func TestAtomicPullPreservesExistingFileOnCorruptedStream(t *testing.T) {
	var validTar bytes.Buffer
	gz := gzip.NewWriter(&validTar)
	tw := tar.NewWriter(gz)
	payload := bytes.Repeat([]byte("corrupted-replacement-"), 512)
	_ = tw.WriteHeader(&tar.Header{Name: "existing.txt", Mode: 0o644, Size: int64(len(payload)), Typeflag: tar.TypeReg})
	_, _ = tw.Write(payload)
	_ = tw.Close()
	_ = gz.Close()
	// Truncate mid-stream so gzip/tar reader fails while unpacking existing.txt.
	truncated := validTar.Bytes()[:len(validTar.Bytes())/2]

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/health" {
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"ok":true}`))
			return
		}
		w.Header().Set("Content-Type", "application/gzip")
		w.Header().Set("X-Artifact-Type", "directory")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write(truncated)
	}))
	defer srv.Close()

	baseEnv := setupArtifactEnv(t)
	fenv := failoverEnv{
		devctlPath: baseEnv.devctl,
		cfgPath:    filepath.Join(t.TempDir(), "client.json"),
		stateDir:   filepath.Join(t.TempDir(), "state"),
		workDir:    t.TempDir(),
	}
	_ = os.WriteFile(fenv.cfgPath, []byte(`{"base_url":"`+srv.URL+`","token":"test-tok"}`), 0o600)
	t.Cleanup(func() { _ = fenv.runIgnoringErr("pool-stop") })
	dstDir := filepath.Join(t.TempDir(), "pull-dst")
	_ = os.MkdirAll(dstDir, 0o755)
	existingFile := filepath.Join(dstDir, "existing.txt")
	if err := os.WriteFile(existingFile, []byte("original-content"), 0o644); err != nil {
		t.Fatalf("seed existing file: %v", err)
	}

	cmd := exec.Command(fenv.devctlPath, "pull", "~/broken-dir", dstDir)
	cmd.Env = append(os.Environ(), "DEVCTL_CONFIG="+fenv.cfgPath, "DEVCTL_STATE_DIR="+fenv.stateDir)
	if out, err := cmd.CombinedOutput(); err == nil {
		t.Fatalf("expected non-zero exit on truncated directory stream, got ok: %s", string(out))
	}
	got, err := os.ReadFile(existingFile)
	if err != nil {
		t.Fatalf("read existing file after failed pull: %v", err)
	}
	if string(got) != "original-content" {
		t.Fatalf("existing file corrupted on failed pull: got %q", string(got))
	}
}
