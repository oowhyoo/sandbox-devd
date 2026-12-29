package main

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"devd/internal/archiveio"
)

func startMockTransferPool(t *testing.T, handler http.Handler) {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/health" {
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"ok":true}`)
			return
		}
		handler.ServeHTTP(w, r)
	}))
	t.Cleanup(srv.Close)

	cfgFile := filepath.Join(t.TempDir(), "client.json")
	writeTestFile(t, cfgFile, []byte(`{"base_url":"`+srv.URL+`","token":"tok"}`), 0o600)
	t.Setenv("DEVCTL_CONFIG", cfgFile)
	t.Setenv("DEVCTL_STATE_DIR", t.TempDir())
	t.Setenv("DEVCTL_NO_SELF_UPDATE", "1")
	t.Setenv("XDG_CACHE_HOME", t.TempDir())

	doneCh := make(chan int, 1)
	go func() { doneCh <- runPoolDaemon() }()
	waitForPoolPing(t, 2*time.Second)
	t.Cleanup(func() {
		_ = stopPoolDaemon()
		select {
		case <-doneCh:
		case <-time.After(2 * time.Second):
		}
	})
}

func writeTestFile(t *testing.T, path string, data []byte, perm os.FileMode) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		t.Fatalf("mkdir %s: %v", path, err)
	}
	if err := os.WriteFile(path, data, perm); err != nil {
		t.Fatalf("write %s: %v", path, err)
	}
}

func sha256Hex(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

func TestPushParseArgs(t *testing.T) {
	t.Setenv("DEVCTL_AUTO_TILDE", "0")

	t.Run("flags and cwd resolution", func(t *testing.T) {
		opts, err := parsePushArgs([]string{"-C", "projects/app", "--include-all", "--mode", "0755", "local.bin", "bin/remote.bin"})
		if err != nil {
			t.Fatalf("parsePushArgs: %v", err)
		}
		want := pushOpts{localPath: "local.bin", remotePath: "projects/app/bin/remote.bin", cwd: "projects/app", mode: "0755", includeAll: true}
		if opts != want {
			t.Fatalf("got %+v, want %+v", opts, want)
		}
	})

	t.Run("equals flags and absolute remote ignores cwd", func(t *testing.T) {
		opts, err := parsePushArgs([]string{"--cwd=/srv/base", "--mode=0600", "a.txt", "/etc/a.txt"})
		if err != nil {
			t.Fatalf("parsePushArgs: %v", err)
		}
		if opts.localPath != "a.txt" || opts.remotePath != "/etc/a.txt" || opts.mode != "0600" || opts.cwd != "/srv/base" {
			t.Fatalf("unexpected opts: %+v", opts)
		}
	})

	errCases := []struct {
		name, wantErr string
		args          []string
	}{
		{"no args", "usage:", nil},
		{"missing remote", "usage:", []string{"only-local.txt"}},
		{"too many positionals", "usage:", []string{"a", "b", "c"}},
		{"unknown flag", "unknown option", []string{"--bogus", "a", "b"}},
		{"missing -C value", "unknown option", []string{"a", "b", "-C"}},
		{"missing --mode value", "unknown option", []string{"a", "b", "--mode"}},
	}
	for _, tc := range errCases {
		t.Run("error/"+tc.name, func(t *testing.T) {
			if _, err := parsePushArgs(tc.args); err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("parsePushArgs(%v) err = %v, want %q", tc.args, err, tc.wantErr)
			}
		})
	}
}

func TestShouldGzipFile(t *testing.T) {
	cases := []struct {
		path string
		size int64
		want bool
	}{
		{"notes.txt", archiveio.MinGzipBytes - 1, false},
		{"notes.txt", archiveio.MinGzipBytes, true},
		{"data.json", archiveio.MinGzipBytes * 2, true},
		{"archive.tar.gz", archiveio.MinGzipBytes * 2, false},
		{"photo.png", archiveio.MinGzipBytes * 2, false},
	}
	for _, tc := range cases {
		if got := shouldGzipFile(tc.path, tc.size); got != tc.want {
			t.Errorf("shouldGzipFile(%q, %d) = %v, want %v", tc.path, tc.size, got, tc.want)
		}
	}
}

func TestPullParseArgs(t *testing.T) {
	t.Setenv("DEVCTL_AUTO_TILDE", "0")

	t.Run("single remote with cwd and include-all", func(t *testing.T) {
		remotes, localTarget, includeAll, err := parsePullArgs([]string{"-C", "work/repo", "--include-all", "out/report.txt", "./local.txt"})
		if err != nil {
			t.Fatalf("parsePullArgs: %v", err)
		}
		if !reflect.DeepEqual(remotes, []string{"work/repo/out/report.txt"}) || localTarget != "./local.txt" || !includeAll {
			t.Fatalf("got remotes=%v local=%q includeAll=%v", remotes, localTarget, includeAll)
		}
	})

	t.Run("multiple remotes keep absolute and tilde paths", func(t *testing.T) {
		remotes, localTarget, includeAll, err := parsePullArgs([]string{"--cwd=proj", "rel/a.txt", "/abs/b.txt", "~/c.txt", "dest-dir"})
		if err != nil {
			t.Fatalf("parsePullArgs: %v", err)
		}
		want := []string{"proj/rel/a.txt", "/abs/b.txt", "~/c.txt"}
		if !reflect.DeepEqual(remotes, want) || localTarget != "dest-dir" || includeAll {
			t.Fatalf("got remotes=%v local=%q includeAll=%v", remotes, localTarget, includeAll)
		}
	})

	errCases := []struct {
		name, wantErr string
		args          []string
	}{
		{"no args", "usage:", nil},
		{"single positional", "usage:", []string{"only-one"}},
		{"unknown flag", "unknown option", []string{"--unknown", "a", "b"}},
		{"trailing -C", "unknown option", []string{"a", "b", "-C"}},
		{"trailing --cwd", "unknown option", []string{"a", "b", "--cwd"}},
	}
	for _, tc := range errCases {
		t.Run("error/"+tc.name, func(t *testing.T) {
			if _, _, _, err := parsePullArgs(tc.args); err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("parsePullArgs(%v) err = %v, want %q", tc.args, err, tc.wantErr)
			}
		})
	}
}

func TestParsePulledMode(t *testing.T) {
	cases := []struct {
		in   string
		want os.FileMode
	}{
		{"", 0},
		{"0755", 0o755},
		{"0640", 0o640},
		{"not-octal", 0},
		{"0999", 0},
	}
	for _, tc := range cases {
		if got := parsePulledMode(tc.in); got != tc.want {
			t.Errorf("parsePulledMode(%q) = %o, want %o", tc.in, got, tc.want)
		}
	}
}

func TestTransferCommandValidationAndPathErrors(t *testing.T) {
	t.Setenv("DEVCTL_AUTO_TILDE", "0")

	t.Run("push invalid args exit 2", func(t *testing.T) {
		code, stdout, stderr := captureEditStreams(t, func() int { return cmdPush([]string{"--bad-flag", "a", "b"}) })
		if code != 2 || stdout != "" || !strings.Contains(stderr, "unknown option") {
			t.Fatalf("got code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
	})

	t.Run("push nonexistent local path exits 1", func(t *testing.T) {
		missing := filepath.Join(t.TempDir(), "does-not-exist.txt")
		code, stdout, stderr := captureEditStreams(t, func() int { return cmdPush([]string{missing, "remote.txt"}) })
		if code != 1 || stdout != "" || !strings.Contains(stderr, "path does not exist:") {
			t.Fatalf("got code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
	})

	t.Run("pull invalid args exit 2", func(t *testing.T) {
		code, stdout, stderr := captureEditStreams(t, func() int { return cmdPull([]string{"only-remote"}) })
		if code != 2 || stdout != "" || !strings.Contains(stderr, "usage:") {
			t.Fatalf("got code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
	})
}

func TestPushCommandHTTPTransfers(t *testing.T) {
	t.Setenv("DEVCTL_AUTO_TILDE", "0")

	type capturedPut struct {
		path, format, mode, sha, enc string
		body                         []byte
	}
	var (
		mu       sync.Mutex
		lastPut  capturedPut
		respCode = http.StatusOK
		respBody = "ok"
	)

	startMockTransferPool(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPut || r.URL.Path != "/v1/artifacts" {
			http.Error(w, "unexpected route", http.StatusNotFound)
			return
		}
		rawBody, _ := io.ReadAll(r.Body)
		mu.Lock()
		lastPut = capturedPut{
			path:   r.URL.Query().Get("path"),
			format: r.URL.Query().Get("format"),
			mode:   r.URL.Query().Get("mode"),
			sha:    r.Header.Get("X-Content-Sha256"),
			enc:    r.Header.Get("Content-Encoding"),
			body:   rawBody,
		}
		code, body := respCode, respBody
		mu.Unlock()
		w.WriteHeader(code)
		_, _ = io.WriteString(w, body)
	}))

	t.Run("small raw file uncompressed with explicit mode", func(t *testing.T) {
		localFile := filepath.Join(t.TempDir(), "hello.txt")
		payload := []byte("hello devctl push\n")
		writeTestFile(t, localFile, payload, 0o644)
		wantSHA := sha256Hex(payload)

		code, stdout, stderr := captureEditStreams(t, func() int {
			return cmdPush([]string{"-C", "workspace", "--mode", "0750", localFile, "out/hello.txt"})
		})
		if code != 0 || stderr != "" || !strings.Contains(stdout, "pushed 18 bytes sha256="+wantSHA) {
			t.Fatalf("cmdPush raw: code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
		mu.Lock()
		got := lastPut
		mu.Unlock()
		if got.path != "workspace/out/hello.txt" || got.format != "raw" || got.mode != "0750" || got.sha != wantSHA || got.enc != "" || !bytes.Equal(got.body, payload) {
			t.Fatalf("unexpected upload: %+v", got)
		}
	})

	t.Run("large compressible file uses gzip transfer", func(t *testing.T) {
		localFile := filepath.Join(t.TempDir(), "big.txt")
		payload := bytes.Repeat([]byte("compressible text line\n"), 300)
		writeTestFile(t, localFile, payload, 0o644)
		wantSHA := sha256Hex(payload)

		code, stdout, stderr := captureEditStreams(t, func() int { return cmdPush([]string{localFile, "remote/big.txt"}) })
		if code != 0 || stderr != "" || !strings.Contains(stdout, "sha256="+wantSHA) {
			t.Fatalf("cmdPush gzip: code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
		mu.Lock()
		got := lastPut
		mu.Unlock()
		if got.enc != "gzip" || got.sha != wantSHA {
			t.Fatalf("expected gzip and sha=%q, got enc=%q sha=%q", wantSHA, got.enc, got.sha)
		}
		gz, err := gzip.NewReader(bytes.NewReader(got.body))
		if err != nil {
			t.Fatalf("gzip.NewReader: %v", err)
		}
		defer gz.Close()
		plain, err := io.ReadAll(gz)
		if err != nil || !bytes.Equal(plain, payload) {
			t.Fatalf("decompressed mismatch: err=%v len=%d", err, len(plain))
		}
	})

	t.Run("directory push uploads tar.gz archive", func(t *testing.T) {
		srcDir := t.TempDir()
		writeTestFile(t, filepath.Join(srcDir, "sub", "item.txt"), []byte("inside-dir"), 0o644)

		code, stdout, stderr := captureEditStreams(t, func() int { return cmdPush([]string{srcDir, "remote/bundle"}) })
		if code != 0 || stderr != "" || !strings.Contains(stdout, "pushed directory ") {
			t.Fatalf("cmdPush dir: code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
		mu.Lock()
		got := lastPut
		mu.Unlock()
		if got.path != "remote/bundle" || got.format != "tar.gz" || got.enc != "" || got.sha != sha256Hex(got.body) {
			t.Fatalf("unexpected dir upload: path=%q format=%q enc=%q sha=%q", got.path, got.format, got.enc, got.sha)
		}
		gz, err := gzip.NewReader(bytes.NewReader(got.body))
		if err != nil {
			t.Fatalf("gzip open tar.gz: %v", err)
		}
		defer gz.Close()
		tr := tar.NewReader(gz)
		found := false
		for {
			hdr, err := tr.Next()
			if err == io.EOF {
				break
			}
			if err != nil {
				t.Fatalf("tar.Next: %v", err)
			}
			if strings.HasSuffix(hdr.Name, "sub/item.txt") {
				data, _ := io.ReadAll(tr)
				found = string(data) == "inside-dir"
			}
		}
		if !found {
			t.Fatalf("uploaded tar.gz missing sub/item.txt")
		}
	})

	t.Run("http error returns exit 1", func(t *testing.T) {
		mu.Lock()
		respCode, respBody = http.StatusForbidden, "forbidden"
		mu.Unlock()
		t.Cleanup(func() {
			mu.Lock()
			respCode, respBody = http.StatusOK, "ok"
			mu.Unlock()
		})

		localFile := filepath.Join(t.TempDir(), "deny.txt")
		writeTestFile(t, localFile, []byte("x"), 0o644)
		code, stdout, stderr := captureEditStreams(t, func() int { return cmdPush([]string{localFile, "remote/deny.txt"}) })
		if code != 1 || stdout != "" || !strings.Contains(stderr, "devctl push: HTTP 403: forbidden") {
			t.Fatalf("got code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
	})
}

func TestPullCommandHTTPTransfers(t *testing.T) {
	t.Setenv("DEVCTL_AUTO_TILDE", "0")

	var (
		mu       sync.Mutex
		seenReqs []string
	)
	dirSrc := t.TempDir()
	writeTestFile(t, filepath.Join(dirSrc, "alpha.txt"), []byte("dir-content"), 0o644)
	var dirArchive bytes.Buffer
	if err := archiveio.PackTarGzDir(&dirArchive, dirSrc, false); err != nil {
		t.Fatalf("PackTarGzDir: %v", err)
	}

	startMockTransferPool(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.Path != "/v1/artifacts" {
			http.Error(w, "unexpected route", http.StatusNotFound)
			return
		}
		p := r.URL.Query().Get("path")
		mu.Lock()
		seenReqs = append(seenReqs, p+"|include_all="+r.URL.Query().Get("include_all"))
		mu.Unlock()

		switch p {
		case "remote/plain.txt":
			data := []byte("plain pulled content\n")
			w.Header().Set("X-Content-Sha256", sha256Hex(data))
			w.Header().Set("X-Artifact-Mode", "0640")
			_, _ = w.Write(data)
		case "remote/gzipped.txt":
			data := []byte("gzipped pulled content\n")
			w.Header().Set("Content-Encoding", "gzip")
			w.Header().Set("X-Content-Sha256", sha256Hex(data))
			gz := gzip.NewWriter(w)
			_, _ = gz.Write(data)
			_ = gz.Close()
		case "remote/bad-sha.txt":
			w.Header().Set("X-Content-Sha256", strings.Repeat("0", 64))
			_, _ = io.WriteString(w, "corrupted")
		case "remote/bad-gzip.txt":
			w.Header().Set("Content-Encoding", "gzip")
			_, _ = io.WriteString(w, "not-a-gzip-stream")
		case "remote/dir":
			w.Header().Set("X-Artifact-Type", "directory")
			_, _ = w.Write(dirArchive.Bytes())
		case "proj/one.txt", "proj/two.txt":
			data := []byte(filepath.Base(p))
			w.Header().Set("X-Content-Sha256", sha256Hex(data))
			_, _ = w.Write(data)
		default:
			http.Error(w, "not found", http.StatusNotFound)
		}
	}))

	t.Run("single raw file creates parent dir verifies sha and mode", func(t *testing.T) {
		dest := filepath.Join(t.TempDir(), "nested", "plain.txt")
		code, stdout, stderr := captureEditStreams(t, func() int { return cmdPull([]string{"remote/plain.txt", dest}) })
		want := []byte("plain pulled content\n")
		if code != 0 || stderr != "" || !strings.Contains(stdout, "pulled "+dest+" sha256="+sha256Hex(want)) {
			t.Fatalf("cmdPull plain: code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
		if got, err := os.ReadFile(dest); err != nil || !bytes.Equal(got, want) {
			t.Fatalf("read pulled file: got=%q err=%v", got, err)
		}
		if runtime.GOOS != "windows" {
			if info, err := os.Stat(dest); err != nil || info.Mode().Perm() != 0o640 {
				t.Fatalf("stat mode: err=%v perm=%o", err, info.Mode().Perm())
			}
		}
	})

	t.Run("gzipped response decompresses and verifies sha", func(t *testing.T) {
		dest := filepath.Join(t.TempDir(), "gzipped.txt")
		code, stdout, stderr := captureEditStreams(t, func() int { return cmdPull([]string{"remote/gzipped.txt", dest}) })
		if code != 0 || stderr != "" || !strings.Contains(stdout, "pulled "+dest) {
			t.Fatalf("cmdPull gzip: code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
		if got, err := os.ReadFile(dest); err != nil || string(got) != "gzipped pulled content\n" {
			t.Fatalf("got content=%q err=%v", got, err)
		}
	})

	t.Run("sha256 mismatch fails and cleans up newly created parent", func(t *testing.T) {
		parent := filepath.Join(t.TempDir(), "new-parent")
		dest := filepath.Join(parent, "bad.txt")
		code, stdout, stderr := captureEditStreams(t, func() int { return cmdPull([]string{"remote/bad-sha.txt", dest}) })
		if code != 1 || stdout != "" || !strings.Contains(stderr, "devctl pull:") {
			t.Fatalf("got code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
		if _, err := os.Stat(parent); !os.IsNotExist(err) {
			t.Fatalf("expected newly created empty parent to be removed, err=%v", err)
		}
	})

	t.Run("invalid gzip stream fails cleanly", func(t *testing.T) {
		dest := filepath.Join(t.TempDir(), "bad-gzip.txt")
		code, stdout, stderr := captureEditStreams(t, func() int { return cmdPull([]string{"remote/bad-gzip.txt", dest}) })
		if code != 1 || stdout != "" || !strings.Contains(stderr, "invalid gzip stream") {
			t.Fatalf("got code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
	})

	t.Run("directory response extracts tar.gz archive", func(t *testing.T) {
		destDir := filepath.Join(t.TempDir(), "extracted")
		code, stdout, stderr := captureEditStreams(t, func() int { return cmdPull([]string{"remote/dir", destDir}) })
		if code != 0 || stderr != "" || !strings.Contains(stdout, "pulled directory "+destDir) {
			t.Fatalf("cmdPull dir: code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
		if got, err := os.ReadFile(filepath.Join(destDir, "alpha.txt")); err != nil || string(got) != "dir-content" {
			t.Fatalf("extracted file = %q, err = %v", got, err)
		}
	})

	t.Run("multiple remotes with -C and --include-all save into target dir", func(t *testing.T) {
		mu.Lock()
		seenReqs = nil
		mu.Unlock()

		destDir := filepath.Join(t.TempDir(), "multi")
		code, _, stderr := captureEditStreams(t, func() int {
			return cmdPull([]string{"-C", "proj", "--include-all", "one.txt", "two.txt", destDir})
		})
		if code != 0 || stderr != "" {
			t.Fatalf("cmdPull multi: code=%d stderr=%q", code, stderr)
		}
		b1, err1 := os.ReadFile(filepath.Join(destDir, "one.txt"))
		b2, err2 := os.ReadFile(filepath.Join(destDir, "two.txt"))
		if err1 != nil || err2 != nil || string(b1) != "one.txt" || string(b2) != "two.txt" {
			t.Fatalf("multi pull files: one=(%q,%v) two=(%q,%v)", b1, err1, b2, err2)
		}
		mu.Lock()
		reqs := append([]string(nil), seenReqs...)
		mu.Unlock()
		want := []string{"proj/one.txt|include_all=true", "proj/two.txt|include_all=true"}
		if !reflect.DeepEqual(reqs, want) {
			t.Fatalf("seenReqs = %v, want %v", reqs, want)
		}
	})

	t.Run("multiple remotes fails when local target is an existing file", func(t *testing.T) {
		fileTarget := filepath.Join(t.TempDir(), "not-a-dir")
		writeTestFile(t, fileTarget, []byte("x"), 0o644)
		code, stdout, stderr := captureEditStreams(t, func() int {
			return cmdPull([]string{"proj/one.txt", "proj/two.txt", fileTarget})
		})
		if code != 1 || stdout != "" || !strings.Contains(stderr, "devctl pull:") {
			t.Fatalf("got code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
	})

	t.Run("http 404 returns exit 1", func(t *testing.T) {
		dest := filepath.Join(t.TempDir(), "missing.txt")
		code, stdout, stderr := captureEditStreams(t, func() int { return cmdPull([]string{"remote/missing.txt", dest}) })
		if code != 1 || stdout != "" || !strings.Contains(stderr, "devctl pull: HTTP 404: not found") {
			t.Fatalf("got code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
	})
}
