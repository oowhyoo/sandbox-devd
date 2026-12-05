package e2e_test

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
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

func TestDirectorySyncAndZipSlipDefense(t *testing.T) {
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

	// 3. POST /v1/artifacts/stat mixed paths & >2000 limit check
	statPayload, _ := json.Marshal(map[string]any{
		"paths": []string{"~/workspace/proj/pkg/sub/app.go", "~/workspace/proj/bin", "~/workspace/proj/missing.txt"},
	})
	statReq, _ := http.NewRequest(http.MethodPost, env.baseURL+"/v1/artifacts/stat", bytes.NewReader(statPayload))
	statReq.Header.Set("Authorization", "Bearer "+env.token)
	statReq.Header.Set("Content-Type", "application/json")
	statResp, err := http.DefaultClient.Do(statReq)
	if err != nil {
		t.Fatalf("POST stat: %v", err)
	}
	statBody, _ := io.ReadAll(statResp.Body)
	statResp.Body.Close()
	if statResp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 from stat, got %d %s", statResp.StatusCode, string(statBody))
	}
	var statDoc struct {
		OK      bool `json:"ok"`
		Entries []struct {
			Exists bool   `json:"exists"`
			Type   string `json:"type"`
			SHA256 string `json:"sha256"`
		} `json:"entries"`
	}
	_ = json.Unmarshal(statBody, &statDoc)
	if !statDoc.OK || len(statDoc.Entries) != 3 || !statDoc.Entries[0].Exists || statDoc.Entries[0].Type != "file" || len(statDoc.Entries[0].SHA256) != 64 || statDoc.Entries[1].Type != "directory" || statDoc.Entries[2].Exists {
		t.Fatalf("unexpected stat entries: %s", string(statBody))
	}

	overPaths := make([]string, 2001)
	for i := range overPaths {
		overPaths[i] = "~/a"
	}
	overRaw, _ := json.Marshal(map[string]any{"paths": overPaths})
	overReq, _ := http.NewRequest(http.MethodPost, env.baseURL+"/v1/artifacts/stat", bytes.NewReader(overRaw))
	overReq.Header.Set("Authorization", "Bearer "+env.token)
	overResp, _ := http.DefaultClient.Do(overReq)
	overResp.Body.Close()
	if overResp.StatusCode != http.StatusBadRequest {
		t.Fatalf("expected 400 for >2000 stat paths, got %d", overResp.StatusCode)
	}

	// 4. Incremental devctl sync (excludes .git/node_modules/__pycache__, 2nd sync 0 bytes, 3rd sync 1 file)
	syncSrc := filepath.Join(t.TempDir(), "sync-src")
	_ = os.MkdirAll(filepath.Join(syncSrc, ".git"), 0o755)
	_ = os.MkdirAll(filepath.Join(syncSrc, "node_modules", "pkg"), 0o755)
	_ = os.MkdirAll(filepath.Join(syncSrc, "__pycache__"), 0o755)
	_ = os.MkdirAll(filepath.Join(syncSrc, "src"), 0o755)
	_ = os.WriteFile(filepath.Join(syncSrc, ".git", "HEAD"), []byte("ref: refs/heads/main\n"), 0o644)
	_ = os.WriteFile(filepath.Join(syncSrc, "node_modules", "pkg", "index.js"), []byte("nope"), 0o644)
	_ = os.WriteFile(filepath.Join(syncSrc, "__pycache__", "mod.pyc"), []byte("nope"), 0o644)
	fileA := filepath.Join(syncSrc, "src", "a.py")
	fileB := filepath.Join(syncSrc, "src", "b.py")
	_ = os.WriteFile(fileA, []byte("print('a1')\n"), 0o644)
	_ = os.WriteFile(fileB, []byte("print('b1')\n"), 0o644)

	out1, stderr, code := env.execDevctl("sync", syncSrc, "~/synced-app")
	if code != 0 {
		t.Fatalf("1st sync failed (%d): %s", code, stderr)
	}
	if _, err := os.Stat(filepath.Join(env.homeDir, "synced-app", ".git")); !os.IsNotExist(err) {
		t.Fatalf(".git should have been excluded from sync")
	}
	if _, err := os.Stat(filepath.Join(env.homeDir, "synced-app", "node_modules")); !os.IsNotExist(err) {
		t.Fatalf("node_modules should have been excluded from sync")
	}

	out2, stderr, code := env.execDevctl("sync", syncSrc, "~/synced-app")
	if code != 0 || !strings.Contains(out2, "uploaded_bytes=0") {
		t.Fatalf("2nd sync expected uploaded_bytes=0, code=%d out=%q err=%q (1st=%q)", code, out2, stderr, out1)
	}

	_ = os.WriteFile(fileA, []byte("print('a2-updated')\n"), 0o644)
	out3, stderr, code := env.execDevctl("sync", syncSrc, "~/synced-app")
	if code != 0 || !strings.Contains(out3, "uploaded_files=1") {
		t.Fatalf("3rd sync expected uploaded_files=1, code=%d out=%q err=%q", code, out3, stderr)
	}
	gotA, _ := os.ReadFile(filepath.Join(env.homeDir, "synced-app", "src", "a.py"))
	if string(gotA) != "print('a2-updated')\n" {
		t.Fatalf("expected updated a.py on remote, got %q", string(gotA))
	}
}

func TestFilteredDirectoryPullAndBatchDelete(t *testing.T) {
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
	postDelete := func(paths []string) (int, string) {
		raw, _ := json.Marshal(map[string]any{"paths": paths})
		req, _ := http.NewRequest(http.MethodPost, env.baseURL+"/v1/artifacts/delete", bytes.NewReader(raw))
		req.Header.Set("Authorization", "Bearer "+env.token)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("POST delete: %v", err)
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		return resp.StatusCode, string(body)
	}
	for _, tc := range []struct {
		paths []string
		code  int
		sub   string
	}{
		{[]string{}, http.StatusBadRequest, "ERR_INVALID_SPEC"},
		{make([]string, 2001), http.StatusBadRequest, "ERR_INVALID_SPEC"},
		{[]string{"/etc/passwd"}, http.StatusForbidden, "/etc/passwd"},
		{[]string{"~/.config/devd/config.json"}, http.StatusForbidden, "ERR_PROTECTED_PATH"},
		{[]string{"~/filter-proj/src"}, http.StatusConflict, "ERR_CONFLICT"},
	} {
		if code, body := postDelete(tc.paths); code != tc.code || !strings.Contains(body, tc.sub) {
			t.Fatalf("want %d/%s, got %d %s", tc.code, tc.sub, code, body)
		}
	}
	delDir := filepath.Join(env.homeDir, "del-batch")
	_ = os.MkdirAll(delDir, 0o755)
	regFile, keepFile, symFile := filepath.Join(delDir, "a.txt"), filepath.Join(delDir, "keep.txt"), filepath.Join(delDir, "sym.txt")
	_ = os.WriteFile(regFile, []byte("a"), 0o644)
	_ = os.WriteFile(keepFile, []byte("keep"), 0o644)
	_ = os.Symlink(keepFile, symFile)
	if code, body := postDelete([]string{"~/del-batch/a.txt", "~/del-batch/sym.txt", "~/del-batch/missing.txt"}); code != http.StatusOK || !strings.Contains(body, `"deleted":2`) {
		t.Fatalf("want 200 deleted=2, got %d %s", code, body)
	}
	_, regErr := os.Lstat(regFile)
	_, symErr := os.Lstat(symFile)
	if _, keepErr := os.Stat(keepFile); !errors.Is(regErr, os.ErrNotExist) || !errors.Is(symErr, os.ErrNotExist) || keepErr != nil {
		t.Fatalf("unexpected post-delete state: reg=%v sym=%v keep=%v", regErr, symErr, keepErr)
	}
}
