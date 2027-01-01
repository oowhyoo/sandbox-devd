package clientembed

import (
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"
)

func writeTestBinary(t *testing.T, dir, name string, data []byte) string {
	t.Helper()
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatalf("mkdir %s: %v", dir, err)
	}
	p := filepath.Join(dir, name)
	if err := os.WriteFile(p, data, 0o755); err != nil {
		t.Fatalf("write %s: %v", p, err)
	}
	t.Cleanup(func() {
		clientMu.Lock()
		delete(shaCache, p)
		clientMu.Unlock()
	})
	return p
}

func sha256Hex(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

func chdirTemp(t *testing.T, dir string) {
	t.Helper()
	orig, err := os.Getwd()
	if err != nil {
		t.Fatalf("getwd: %v", err)
	}
	if err := os.Chdir(dir); err != nil {
		t.Fatalf("chdir %s: %v", dir, err)
	}
	t.Cleanup(func() {
		_ = os.Chdir(orig)
	})
}

func TestIsSafeTargetToken(t *testing.T) {
	cases := []struct {
		tok  string
		want bool
	}{
		{"", true},
		{"linux", true},
		{"amd64", true},
		{"arm64", true},
		{"windows", true},
		{"darwin", true},
		{"a123456789012345", true},   // 16 chars
		{"a1234567890123456", false}, // 17 chars
		{"Linux", false},
		{"amd_64", false},
		{"x86-64", false},
		{"../linux", false},
		{"linux/amd64", false},
		{"linux ", false},
		{"amd.64", false},
	}
	for _, tc := range cases {
		if got := isSafeTargetToken(tc.tok); got != tc.want {
			t.Errorf("isSafeTargetToken(%q) = %v, want %v", tc.tok, got, tc.want)
		}
	}
}

func TestTargetBinaryNames(t *testing.T) {
	// Explicit non-host target should not include plain devctl fallback.
	otherOS, otherArch := "windows", "arm64"
	if runtime.GOOS == "windows" && runtime.GOARCH == "arm64" {
		otherOS, otherArch = "darwin", "amd64"
	}
	gotOther := targetBinaryNames(otherOS, otherArch)
	wantExt := ""
	if otherOS == "windows" {
		wantExt = ".exe"
	}
	wantOther := []string{"devctl-" + otherOS + "-" + otherArch + wantExt}
	if !slices.Equal(gotOther, wantOther) {
		t.Errorf("targetBinaryNames(%q, %q) = %v, want %v", otherOS, otherArch, gotOther, wantOther)
	}

	// Explicit host target includes plain devctl(.exe).
	hostExt := ""
	if runtime.GOOS == "windows" {
		hostExt = ".exe"
	}
	gotHost := targetBinaryNames(runtime.GOOS, runtime.GOARCH)
	wantHost := []string{
		"devctl-" + runtime.GOOS + "-" + runtime.GOARCH + hostExt,
		"devctl" + hostExt,
	}
	if !slices.Equal(gotHost, wantHost) {
		t.Errorf("targetBinaryNames(host) = %v, want %v", gotHost, wantHost)
	}

	// Default (empty) target includes linux arch, linux-amd64, and host binary name.
	gotDefault := targetBinaryNames("", "")
	wantDefault := []string{
		"devctl-linux-" + runtime.GOARCH,
		"devctl-linux-amd64",
		"devctl" + hostExt,
	}
	if !slices.Equal(gotDefault, wantDefault) {
		t.Errorf("targetBinaryNames(default) = %v, want %v", gotDefault, wantDefault)
	}
}

func TestCmpStr(t *testing.T) {
	if got := cmpStr("linux", "default"); got != "linux" {
		t.Errorf("cmpStr(non-empty) = %q, want %q", got, "linux")
	}
	if got := cmpStr("", "default"); got != "default" {
		t.Errorf("cmpStr(empty) = %q, want %q", got, "default")
	}
}

func TestIsUsableBinary(t *testing.T) {
	tmp := t.TempDir()
	if isUsableBinary(filepath.Join(tmp, "missing")) {
		t.Error("missing file should not be usable")
	}
	if isUsableBinary(tmp) {
		t.Error("directory should not be usable")
	}
	empty := filepath.Join(tmp, "empty")
	if err := os.WriteFile(empty, nil, 0o644); err != nil {
		t.Fatalf("write empty: %v", err)
	}
	if isUsableBinary(empty) {
		t.Error("empty file should not be usable")
	}
	valid := writeTestBinary(t, tmp, "valid", []byte("bin"))
	if !isUsableBinary(valid) {
		t.Error("non-empty regular file should be usable")
	}
}

func TestFindBinaryInDirs(t *testing.T) {
	dir1 := t.TempDir()
	dir2 := t.TempDir()

	// Empty file in dir1 should be skipped in favor of valid file in dir2.
	writeTestBinary(t, dir1, "devctl-linux-amd64", nil)
	want := writeTestBinary(t, dir2, "devctl-linux-amd64", []byte("payload"))
	writeTestBinary(t, dir1, "devctl", []byte("fallback"))

	got := findBinaryInDirs([]string{"../escape", "sub/devctl", "devctl-linux-amd64", "devctl"}, []string{dir1, dir2})
	if got != want {
		t.Errorf("findBinaryInDirs = %q, want %q", got, want)
	}

	if none := findBinaryInDirs([]string{"nonexistent"}, []string{dir1, dir2}); none != "" {
		t.Errorf("findBinaryInDirs(missing) = %q, want empty", none)
	}
}

func TestResolveClientBinaryForTarget(t *testing.T) {
	tmp := t.TempDir()
	chdirTemp(t, tmp)

	// Invalid targets rejected before env lookup.
	envBin := writeTestBinary(t, tmp, "override-devctl", []byte("override-bytes"))
	t.Setenv("DEVD_CLIENT_BIN", envBin)

	for _, tc := range []struct{ os, arch string }{
		{"../linux", "amd64"},
		{"linux", "amd_64"},
		{"bad!os", "amd64"},
		{"linux", strings.Repeat("a", 17)},
	} {
		if _, err := ResolveClientBinaryForTarget(tc.os, tc.arch); !errors.Is(err, errInvalidTarget) {
			t.Errorf("ResolveClientBinaryForTarget(%q, %q) err = %v, want errInvalidTarget", tc.os, tc.arch, err)
		}
	}

	// Valid DEVD_CLIENT_BIN override takes precedence.
	got, err := ResolveClientBinaryForTarget(" Linux ", " AMD64 ")
	if err != nil || got != envBin {
		t.Fatalf("DEVD_CLIENT_BIN override got (%q, %v), want (%q, nil)", got, err, envBin)
	}

	// Empty or missing DEVD_CLIENT_BIN falls back to bin/ directory in cwd.
	emptyBin := writeTestBinary(t, tmp, "empty-devctl", nil)
	t.Setenv("DEVD_CLIENT_BIN", emptyBin)
	binDir := filepath.Join(tmp, "bin")
	writeTestBinary(t, binDir, "devctl-plan9-mips64", []byte("plan9-bin"))
	wantRel := filepath.Join("bin", "devctl-plan9-mips64")

	got, err = ResolveClientBinaryForTarget("plan9", "mips64")
	if err != nil || got != wantRel {
		t.Fatalf("bin/ fallback got (%q, %v), want (%q, nil)", got, err, wantRel)
	}

	// Missing binary returns wrapped os.ErrNotExist.
	t.Setenv("DEVD_CLIENT_BIN", "")
	_, err = ResolveClientBinaryForTarget("plan9", "riscv64")
	if !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("missing target err = %v, want os.ErrNotExist", err)
	}
	if !strings.Contains(err.Error(), "plan9/riscv64") {
		t.Errorf("missing target err %q should mention plan9/riscv64", err.Error())
	}

	// Default target error message includes "default/default".
	_, err = ResolveClientBinaryForTarget("", "")
	if errors.Is(err, os.ErrNotExist) && !strings.Contains(err.Error(), "default/default") {
		t.Errorf("default missing err %q should mention default/default", err.Error())
	}
}

func TestClientSHA256ForTargetAndCache(t *testing.T) {
	tmp := t.TempDir()
	chdirTemp(t, tmp)

	data1 := []byte("first-binary-content")
	binPath := writeTestBinary(t, tmp, "devctl-bin", data1)
	t.Setenv("DEVD_CLIENT_BIN", binPath)

	gotPath, gotSHA, gotSize, err := ClientSHA256ForTarget("linux", "amd64")
	if err != nil {
		t.Fatalf("ClientSHA256ForTarget: %v", err)
	}
	if gotPath != binPath {
		t.Errorf("path = %q, want %q", gotPath, binPath)
	}
	if gotSHA != sha256Hex(data1) {
		t.Errorf("sha = %q, want %q", gotSHA, sha256Hex(data1))
	}
	if gotSize != int64(len(data1)) {
		t.Errorf("size = %d, want %d", gotSize, len(data1))
	}

	// Cache hit path via ClientSHA256ForTarget.
	cPath, cSHA, cSize, err := ClientSHA256ForTarget("linux", "amd64")
	if err != nil {
		t.Fatalf("ClientSHA256ForTarget cache hit: %v", err)
	}
	if cPath != binPath || cSHA != gotSHA || cSize != gotSize {
		t.Errorf("ClientSHA256ForTarget cache mismatch: (%q, %q, %d)", cPath, cSHA, cSize)
	}

	// Modify file content and mtime to force cache invalidation.
	data2 := []byte("second-binary-content-updated")
	if err := os.WriteFile(binPath, data2, 0o755); err != nil {
		t.Fatalf("rewrite binary: %v", err)
	}
	future := time.Now().Add(2 * time.Second)
	if err := os.Chtimes(binPath, future, future); err != nil {
		t.Fatalf("chtimes: %v", err)
	}

	_, gotSHA2, gotSize2, err := ClientSHA256ForTarget("linux", "amd64")
	if err != nil {
		t.Fatalf("ClientSHA256ForTarget after update: %v", err)
	}
	if gotSHA2 != sha256Hex(data2) || gotSize2 != int64(len(data2)) {
		t.Errorf("cache did not refresh: got (%q, %d), want (%q, %d)", gotSHA2, gotSize2, sha256Hex(data2), len(data2))
	}

	// Error propagation on invalid target.
	if _, _, _, err := ClientSHA256ForTarget("bad/os", "amd64"); !errors.Is(err, errInvalidTarget) {
		t.Errorf("invalid target err = %v, want errInvalidTarget", err)
	}
}

func TestHandleClient(t *testing.T) {
	tmp := t.TempDir()
	chdirTemp(t, tmp)

	payload := bytes.Repeat([]byte("devctl-client-binary-data-"), 64)
	wantSHA := sha256Hex(payload)
	binPath := writeTestBinary(t, tmp, "devctl-test", payload)

	// 1. Plain (uncompressed) 200 OK.
	t.Setenv("DEVD_CLIENT_BIN", binPath)
	req := httptest.NewRequest(http.MethodGet, "/v1/client?os=linux&arch=amd64", nil)
	rec := httptest.NewRecorder()
	HandleClient(rec, req)

	res := rec.Result()
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		t.Fatalf("plain status = %d, want 200", res.StatusCode)
	}
	if got := res.Header.Get("Content-Type"); got != "application/octet-stream" {
		t.Errorf("Content-Type = %q, want application/octet-stream", got)
	}
	if got := res.Header.Get("X-Devctl-Version"); got != ServerVersion {
		t.Errorf("X-Devctl-Version = %q, want %q", got, ServerVersion)
	}
	if got := res.Header.Get("X-Content-Sha256"); got != wantSHA {
		t.Errorf("X-Content-Sha256 = %q, want %q", got, wantSHA)
	}
	if got := res.Header.Get("Content-Length"); got != strconv.Itoa(len(payload)) {
		t.Errorf("Content-Length = %q, want %d", got, len(payload))
	}
	if got := res.Header.Get("Content-Encoding"); got != "" {
		t.Errorf("unexpected Content-Encoding: %q", got)
	}
	body, err := io.ReadAll(res.Body)
	if err != nil {
		t.Fatalf("read plain body: %v", err)
	}
	if !bytes.Equal(body, payload) {
		t.Error("plain body bytes mismatch")
	}

	// 2. Gzip-encoded 200 OK (case-insensitive Accept-Encoding).
	gzReq := httptest.NewRequest(http.MethodGet, "/v1/client?os=linux&arch=amd64", nil)
	gzReq.Header.Set("Accept-Encoding", "br, GZIP")
	gzRec := httptest.NewRecorder()
	HandleClient(gzRec, gzReq)

	gzRes := gzRec.Result()
	defer gzRes.Body.Close()
	if gzRes.StatusCode != http.StatusOK {
		t.Fatalf("gzip status = %d, want 200", gzRes.StatusCode)
	}
	if got := gzRes.Header.Get("Content-Encoding"); got != "gzip" {
		t.Errorf("Content-Encoding = %q, want gzip", got)
	}
	if got := gzRes.Header.Get("Vary"); got != "Accept-Encoding" {
		t.Errorf("Vary = %q, want Accept-Encoding", got)
	}
	if got := gzRes.Header.Get("X-Content-Sha256"); got != wantSHA {
		t.Errorf("gzip X-Content-Sha256 = %q, want %q", got, wantSHA)
	}
	gzr, err := gzip.NewReader(gzRes.Body)
	if err != nil {
		t.Fatalf("gzip.NewReader: %v", err)
	}
	defer gzr.Close()
	unzipped, err := io.ReadAll(gzr)
	if err != nil {
		t.Fatalf("read gzip body: %v", err)
	}
	if !bytes.Equal(unzipped, payload) {
		t.Error("decompressed body bytes mismatch")
	}

	// 3. Invalid target -> 400 ERR_INVALID_SPEC.
	badReq := httptest.NewRequest(http.MethodGet, "/v1/client?os=../bad&arch=amd64", nil)
	badRec := httptest.NewRecorder()
	HandleClient(badRec, badReq)
	if badRec.Code != http.StatusBadRequest {
		t.Fatalf("invalid target status = %d, want 400", badRec.Code)
	}
	var badErr struct {
		Error struct {
			Code string `json:"code"`
		} `json:"error"`
	}
	if err := json.Unmarshal(badRec.Body.Bytes(), &badErr); err != nil {
		t.Fatalf("decode 400 json: %v", err)
	}
	if badErr.Error.Code != "ERR_INVALID_SPEC" {
		t.Errorf("400 error code = %q, want ERR_INVALID_SPEC", badErr.Error.Code)
	}

	// 4. Missing binary -> 404 ERR_NOT_FOUND.
	t.Setenv("DEVD_CLIENT_BIN", "")
	notFoundReq := httptest.NewRequest(http.MethodGet, "/v1/client?os=plan9&arch=riscv64", nil)
	notFoundRec := httptest.NewRecorder()
	HandleClient(notFoundRec, notFoundReq)
	if notFoundRec.Code != http.StatusNotFound {
		t.Fatalf("missing binary status = %d, want 404", notFoundRec.Code)
	}
	var nfErr struct {
		Error struct {
			Code string `json:"code"`
		} `json:"error"`
	}
	if err := json.Unmarshal(notFoundRec.Body.Bytes(), &nfErr); err != nil {
		t.Fatalf("decode 404 json: %v", err)
	}
	if nfErr.Error.Code != "ERR_NOT_FOUND" {
		t.Errorf("404 error code = %q, want ERR_NOT_FOUND", nfErr.Error.Code)
	}
}

func TestCurrentShortUsername(t *testing.T) {
	u := currentShortUsername()
	if u == "" {
		t.Fatal("currentShortUsername returned empty string")
	}
	if strings.Contains(u, `\`) {
		t.Errorf("currentShortUsername %q should not contain backslash prefix", u)
	}
}

func TestHandleHealth(t *testing.T) {
	tmp := t.TempDir()
	chdirTemp(t, tmp)

	payload := []byte("health-test-binary")
	binPath := writeTestBinary(t, tmp, "devctl-health", payload)
	wantSHA := sha256Hex(payload)

	// With valid client binary.
	t.Setenv("DEVD_CLIENT_BIN", binPath)
	req := httptest.NewRequest(http.MethodGet, "/v1/health?os=linux&arch=amd64", nil)
	rec := httptest.NewRecorder()
	NewHealthHandler(nil)(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); ct != "application/json; charset=utf-8" {
		t.Errorf("Content-Type = %q, want application/json; charset=utf-8", ct)
	}
	var resp HealthResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decode health json: %v", err)
	}
	if !resp.OK {
		t.Error("expected OK=true")
	}
	if resp.APIVersion != "v1" {
		t.Errorf("APIVersion = %q, want v1", resp.APIVersion)
	}
	if resp.ServerVersion != ServerVersion {
		t.Errorf("ServerVersion = %q, want %q", resp.ServerVersion, ServerVersion)
	}
	if resp.OS != runtime.GOOS || resp.Arch != runtime.GOARCH {
		t.Errorf("OS/Arch = %s/%s, want %s/%s", resp.OS, resp.Arch, runtime.GOOS, runtime.GOARCH)
	}
	if resp.Hostname == "" || resp.User == "" || resp.DefaultCWD == "" {
		t.Errorf("expected non-empty hostname/user/default_cwd, got %+v", resp)
	}
	if resp.UID != os.Getuid() {
		t.Errorf("UID = %d, want %d", resp.UID, os.Getuid())
	}
	if resp.TokenExpiresAt != nil {
		t.Errorf("TokenExpiresAt = %v, want nil without claims", resp.TokenExpiresAt)
	}
	if resp.ClientSHA256 != wantSHA {
		t.Errorf("ClientSHA256 = %q, want %q", resp.ClientSHA256, wantSHA)
	}

	// Missing binary or invalid target leaves client_sha256 omitted/empty.
	t.Setenv("DEVD_CLIENT_BIN", "")
	for _, query := range []string{"?os=plan9&arch=riscv64", "?os=../bad&arch=amd64"} {
		r := httptest.NewRequest(http.MethodGet, "/v1/health"+query, nil)
		w := httptest.NewRecorder()
		NewHealthHandler(nil)(w, r)
		if w.Code != http.StatusOK {
			t.Fatalf("health %s status = %d, want 200", query, w.Code)
		}
		var raw map[string]any
		if err := json.Unmarshal(w.Body.Bytes(), &raw); err != nil {
			t.Fatalf("decode raw health %s: %v", query, err)
		}
		if _, exists := raw["client_sha256"]; exists {
			t.Errorf("health %s should omit client_sha256 when unavailable, got %v", query, raw["client_sha256"])
		}
	}
}

func TestNewHealthHandlerIngressURLs(t *testing.T) {
	t.Setenv("DEVD_CLIENT_BIN", "")

	// Empty ingressURLs must omit ingress_urls in JSON.
	recEmpty := httptest.NewRecorder()
	NewHealthHandler(nil)(recEmpty, httptest.NewRequest(http.MethodGet, "/v1/health", nil))
	if recEmpty.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", recEmpty.Code)
	}
	var rawEmpty map[string]any
	if err := json.Unmarshal(recEmpty.Body.Bytes(), &rawEmpty); err != nil {
		t.Fatalf("unmarshal empty health: %v", err)
	}
	if _, exists := rawEmpty["ingress_urls"]; exists {
		t.Fatalf("expected ingress_urls omitted when empty, got %v", rawEmpty["ingress_urls"])
	}

	// Configured ingressURLs must serialize cleanly and clone input slice defensively.
	src := []string{"https://a.example.com/devd", "https://b.example.com:2053"}
	h := NewHealthHandler(src)
	src[0] = "https://mutated.example.com"

	rec := httptest.NewRecorder()
	h(rec, httptest.NewRequest(http.MethodGet, "/v1/health", nil))
	var resp HealthResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("unmarshal health: %v", err)
	}
	want := []string{"https://a.example.com/devd", "https://b.example.com:2053"}
	if !slices.Equal(resp.IngressURLs, want) {
		t.Fatalf("IngressURLs = %v, want %v", resp.IngressURLs, want)
	}
}
