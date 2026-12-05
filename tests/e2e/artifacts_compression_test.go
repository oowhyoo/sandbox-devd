package e2e_test

import (
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestArtifactsTransparentGzipAndBatchSync(t *testing.T) {
	env := setupArtifactEnv(t)

	// 1. PUT /v1/artifacts?format=raw with Content-Encoding: gzip decompresses and verifies original SHA-256
	plain := bytes.Repeat([]byte("func hello() string { return \"compressible-source-code\" }\n"), 400)
	plainSum := sha256.Sum256(plain)
	plainHex := hex.EncodeToString(plainSum[:])

	var gzBuf bytes.Buffer
	gzw := gzip.NewWriter(&gzBuf)
	_, _ = gzw.Write(plain)
	_ = gzw.Close()

	putURL := env.baseURL + "/v1/artifacts?path=" + url.QueryEscape("~/compressed/app.go") + "&format=raw&mode=0640"
	putReq, _ := http.NewRequest(http.MethodPut, putURL, bytes.NewReader(gzBuf.Bytes()))
	putReq.Header.Set("Authorization", "Bearer "+env.token)
	putReq.Header.Set("Content-Encoding", "gzip")
	putReq.Header.Set("X-Content-Sha256", plainHex)
	putResp, err := http.DefaultClient.Do(putReq)
	if err != nil {
		t.Fatalf("gzip PUT failed: %v", err)
	}
	putBody, _ := io.ReadAll(putResp.Body)
	putResp.Body.Close()
	if putResp.StatusCode != http.StatusOK {
		t.Fatalf("expected 200 for gzip PUT, got %d: %s", putResp.StatusCode, string(putBody))
	}

	storedPath := filepath.Join(env.homeDir, "compressed", "app.go")
	storedBytes, err := os.ReadFile(storedPath)
	if err != nil || !bytes.Equal(storedBytes, plain) {
		t.Fatalf("stored bytes do not match original plain content (err=%v len=%d want=%d)", err, len(storedBytes), len(plain))
	}

	// 2. GET /v1/artifacts with Accept-Encoding: gzip returns Content-Encoding: gzip for compressible >=4KiB files
	tr := &http.Transport{DisableCompression: true}
	rawClient := &http.Client{Transport: tr}
	getReq, _ := http.NewRequest(http.MethodGet, env.baseURL+"/v1/artifacts?path="+url.QueryEscape("~/compressed/app.go"), nil)
	getReq.Header.Set("Authorization", "Bearer "+env.token)
	getReq.Header.Set("Accept-Encoding", "gzip")
	getResp, err := rawClient.Do(getReq)
	if err != nil {
		t.Fatalf("gzip GET failed: %v", err)
	}
	wireBytes, _ := io.ReadAll(getResp.Body)
	getResp.Body.Close()
	if getResp.Header.Get("Content-Encoding") != "gzip" {
		t.Fatalf("expected Content-Encoding: gzip on >=4KiB .go file, got %q", getResp.Header.Get("Content-Encoding"))
	}
	if getResp.Header.Get("X-Content-Sha256") != plainHex {
		t.Fatalf("expected X-Content-Sha256 to match uncompressed hash %s, got %q", plainHex, getResp.Header.Get("X-Content-Sha256"))
	}
	if len(wireBytes) >= len(plain)/2 {
		t.Fatalf("expected gzipped wire bytes (%d) to be much smaller than plain (%d)", len(wireBytes), len(plain))
	}

	// Pre-compressed .gz file should NOT be double-gzipped
	alreadyGzPath := filepath.Join(env.homeDir, "compressed", "pre.gz")
	_ = os.WriteFile(alreadyGzPath, bytes.Repeat([]byte{0x1f, 0x8b, 0x08, 0x00}, 2048), 0o644)
	getPreReq, _ := http.NewRequest(http.MethodGet, env.baseURL+"/v1/artifacts?path="+url.QueryEscape("~/compressed/pre.gz"), nil)
	getPreReq.Header.Set("Authorization", "Bearer "+env.token)
	getPreReq.Header.Set("Accept-Encoding", "gzip")
	getPreResp, err := rawClient.Do(getPreReq)
	if err != nil {
		t.Fatalf("pre.gz GET failed: %v", err)
	}
	_, _ = io.Copy(io.Discard, getPreResp.Body)
	getPreResp.Body.Close()
	if getPreResp.Header.Get("Content-Encoding") == "gzip" {
		t.Fatalf("expected pre-compressed .gz file NOT to be double-gzipped")
	}

	// 3. devctl push & pull roundtrip on compressible file preserves exact bytes
	localDir := t.TempDir()
	srcFile := filepath.Join(localDir, "large.json")
	dstFile := filepath.Join(localDir, "pulled.json")
	_ = os.WriteFile(srcFile, plain, 0o644)
	_, errOut, code := env.execDevctl("push", srcFile, "~/compressed/large.json")
	if code != 0 {
		t.Fatalf("devctl push failed (%d): %s", code, errOut)
	}
	_, errOut, code = env.execDevctl("pull", "~/compressed/large.json", dstFile)
	if code != 0 {
		t.Fatalf("devctl pull failed (%d): %s", code, errOut)
	}
	pulledBytes, _ := os.ReadFile(dstFile)
	if !bytes.Equal(pulledBytes, plain) {
		t.Fatalf("devctl pull mismatch after transparent gzip")
	}

	// 4. devctl sync batches >=2 changed files via tar.gz and preserves exec bits
	syncSrc := filepath.Join(localDir, "batch-repo")
	_ = os.MkdirAll(filepath.Join(syncSrc, "bin"), 0o755)
	_ = os.MkdirAll(filepath.Join(syncSrc, "pkg"), 0o755)
	_ = os.WriteFile(filepath.Join(syncSrc, "bin", "run.sh"), []byte("#!/bin/sh\necho ok\n"), 0o755)
	_ = os.Chmod(filepath.Join(syncSrc, "bin", "run.sh"), 0o755)
	for i := 0; i < 5; i++ {
		name := filepath.Join(syncSrc, "pkg", "m"+string(rune('0'+i))+".go")
		_ = os.WriteFile(name, plain, 0o644)
	}
	out1, err1, code1 := env.execDevctl("sync", syncSrc, "~/batch-dst")
	if code1 != 0 || !strings.Contains(out1, "mode=batch_tar_gz") || !strings.Contains(out1, "uploaded_files=6") {
		t.Fatalf("expected batch_tar_gz sync of 6 files, code=%d out=%q err=%q", code1, out1, err1)
	}
	runInfo, err := os.Stat(filepath.Join(env.homeDir, "batch-dst", "bin", "run.sh"))
	if err != nil || runInfo.Mode().Perm()&0o111 == 0 {
		t.Fatalf("expected executable bit preserved after batch sync, info=%v err=%v", runInfo, err)
	}
	out2, err2, code2 := env.execDevctl("sync", syncSrc, "~/batch-dst")
	if code2 != 0 || !strings.Contains(out2, "uploaded_bytes=0") {
		t.Fatalf("expected 0-byte noop on 2nd sync, code=%d out=%q err=%q", code2, out2, err2)
	}
}
