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
	"net/url"
	"os"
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
