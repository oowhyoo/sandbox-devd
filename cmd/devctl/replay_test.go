package main

import (
	"bytes"
	"compress/gzip"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

type errReader struct {
	err error
}

func (e errReader) Read([]byte) (int, error) {
	return 0, e.err
}

type trackingReader struct {
	r     io.Reader
	nRead int64
}

func (tr *trackingReader) Read(p []byte) (int, error) {
	n, err := tr.r.Read(p)
	tr.nRead += int64(n)
	return n, err
}

func TestReadReplayBody_NilAndEmptyGet(t *testing.T) {
	reqNil, err := http.NewRequest(http.MethodPost, "http://example.test/run", nil)
	if err != nil {
		t.Fatalf("NewRequest: %v", err)
	}
	rb, err := readReplayBody(reqNil)
	if err != nil {
		t.Fatalf("readReplayBody(nil): %v", err)
	}
	if !rb.replayable || len(rb.data) != 0 || rb.localPath != "" {
		t.Fatalf("unexpected replayBody for nil body: %+v", rb)
	}

	reqGet, err := http.NewRequest(http.MethodGet, "http://example.test/status", io.NopCloser(strings.NewReader("")))
	if err != nil {
		t.Fatalf("NewRequest: %v", err)
	}
	reqGet.ContentLength = 0
	rb, err = readReplayBody(reqGet)
	if err != nil {
		t.Fatalf("readReplayBody(empty GET): %v", err)
	}
	if !rb.replayable || len(rb.data) != 0 {
		t.Fatalf("unexpected replayBody for empty GET: %+v", rb)
	}
}

func TestReadReplayBody_BufferedAndLimits(t *testing.T) {
	payload := []byte("hello replay body")
	req, err := http.NewRequest(http.MethodPost, "http://example.test/exec", bytes.NewReader(payload))
	if err != nil {
		t.Fatalf("NewRequest: %v", err)
	}
	rb, err := readReplayBody(req)
	if err != nil {
		t.Fatalf("readReplayBody(small): %v", err)
	}
	if !rb.replayable || !bytes.Equal(rb.data, payload) {
		t.Fatalf("got replayable=%v data=%q, want true %q", rb.replayable, rb.data, payload)
	}

	// Exact boundary: maxBufferedRetryLen is replayable.
	exact := bytes.Repeat([]byte("a"), maxBufferedRetryLen)
	reqExact, _ := http.NewRequest(http.MethodPost, "http://example.test/exec", bytes.NewReader(exact))
	rbExact, err := readReplayBody(reqExact)
	if err != nil {
		t.Fatalf("readReplayBody(exact): %v", err)
	}
	if !rbExact.replayable || len(rbExact.data) != maxBufferedRetryLen {
		t.Fatalf("exact boundary: replayable=%v len=%d", rbExact.replayable, len(rbExact.data))
	}

	// Unknown content length (< 0) is not replayable.
	reqUnknown, _ := http.NewRequest(http.MethodPost, "http://example.test/exec", strings.NewReader("chunked"))
	reqUnknown.ContentLength = -1
	rbUnknown, err := readReplayBody(reqUnknown)
	if err != nil {
		t.Fatalf("readReplayBody(unknown): %v", err)
	}
	if rbUnknown.replayable || rbUnknown.data != nil {
		t.Fatalf("unknown length should not be replayable: %+v", rbUnknown)
	}

	// ContentLength > maxBufferedRetryLen is not replayable.
	reqTooBig, _ := http.NewRequest(http.MethodPost, "http://example.test/exec", strings.NewReader("x"))
	reqTooBig.ContentLength = maxBufferedRetryLen + 1
	rbTooBig, err := readReplayBody(reqTooBig)
	if err != nil {
		t.Fatalf("readReplayBody(too big): %v", err)
	}
	if rbTooBig.replayable || rbTooBig.data != nil {
		t.Fatalf("oversized ContentLength should not be replayable: %+v", rbTooBig)
	}

	// Body actually larger than ContentLength and maxBufferedRetryLen.
	over := bytes.Repeat([]byte("b"), maxBufferedRetryLen+5)
	reqLie, _ := http.NewRequest(http.MethodPost, "http://example.test/exec", bytes.NewReader(over))
	reqLie.ContentLength = 10
	rbLie, err := readReplayBody(reqLie)
	if err != nil {
		t.Fatalf("readReplayBody(overflow): %v", err)
	}
	if rbLie.replayable {
		t.Fatalf("expected non-replayable when actual body exceeds maxBufferedRetryLen")
	}
	if int64(len(rbLie.data)) != maxBufferedRetryLen+1 {
		t.Fatalf("got len=%d, want %d", len(rbLie.data), maxBufferedRetryLen+1)
	}

	// Read error propagation.
	sentinel := errors.New("boom read error")
	reqErr, _ := http.NewRequest(http.MethodPost, "http://example.test/exec", io.NopCloser(errReader{err: sentinel}))
	reqErr.ContentLength = 10
	if _, err := readReplayBody(reqErr); !errors.Is(err, sentinel) {
		t.Fatalf("got err=%v, want %v", err, sentinel)
	}
}

func TestReadReplayBody_LocalFile(t *testing.T) {
	dir := t.TempDir()
	fpath := filepath.Join(dir, "body.bin")
	content := []byte("local file payload content")
	if err := os.WriteFile(fpath, content, 0o600); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}

	// Regular file with whitespace around header path, gzip enabled, and dummy body drained.
	tr := &trackingReader{r: strings.NewReader("drain-me")}
	req, _ := http.NewRequest(http.MethodPut, "http://example.test/upload", io.NopCloser(tr))
	req.Header.Set(hdrLocalBodyFile, "  "+fpath+"  ")
	req.Header.Set(hdrBodyGzip, "1")

	rb, err := readReplayBody(req)
	if err != nil {
		t.Fatalf("readReplayBody(local): %v", err)
	}
	if !rb.replayable || rb.localPath != fpath || rb.rawSize != int64(len(content)) || !rb.gzipBody {
		t.Fatalf("unexpected local replayBody: %+v", rb)
	}
	if tr.nRead != int64(len("drain-me")) {
		t.Fatalf("expected request body to be drained, read %d bytes", tr.nRead)
	}

	// Gzip header != "1" disables gzip.
	reqPlain, _ := http.NewRequest(http.MethodPut, "http://example.test/upload", nil)
	reqPlain.Header.Set(hdrLocalBodyFile, fpath)
	reqPlain.Header.Set(hdrBodyGzip, "0")
	rbPlain, err := readReplayBody(reqPlain)
	if err != nil {
		t.Fatalf("readReplayBody(local plain): %v", err)
	}
	if rbPlain.gzipBody {
		t.Fatalf("expected gzipBody=false for header value '0'")
	}

	// Missing file.
	reqMissing, _ := http.NewRequest(http.MethodPut, "http://example.test/upload", nil)
	reqMissing.Header.Set(hdrLocalBodyFile, filepath.Join(dir, "missing.bin"))
	if _, err := readReplayBody(reqMissing); err == nil || !strings.Contains(err.Error(), "stat local body file") {
		t.Fatalf("expected stat error, got %v", err)
	}

	// Directory (non-regular file).
	reqDir, _ := http.NewRequest(http.MethodPut, "http://example.test/upload", nil)
	reqDir.Header.Set(hdrLocalBodyFile, dir)
	if _, err := readReplayBody(reqDir); err == nil || !strings.Contains(err.Error(), "not a regular file") {
		t.Fatalf("expected non-regular file error, got %v", err)
	}
}

func TestOpenLocalGzipStream(t *testing.T) {
	dir := t.TempDir()
	fpath := filepath.Join(dir, "sample.txt")
	content := bytes.Repeat([]byte("compressible line\n"), 50)
	if err := os.WriteFile(fpath, content, 0o600); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}

	rc, err := openLocalGzipStream(fpath)
	if err != nil {
		t.Fatalf("openLocalGzipStream: %v", err)
	}
	defer rc.Close()

	gzr, err := gzip.NewReader(rc)
	if err != nil {
		t.Fatalf("gzip.NewReader: %v", err)
	}
	defer gzr.Close()

	got, err := io.ReadAll(gzr)
	if err != nil {
		t.Fatalf("ReadAll: %v", err)
	}
	if !bytes.Equal(got, content) {
		t.Fatalf("decompressed content mismatch: got %d bytes, want %d bytes", len(got), len(content))
	}

	if _, err := openLocalGzipStream(filepath.Join(dir, "nope.txt")); err == nil {
		t.Fatalf("expected error for missing file")
	}
}

func TestReplayBodyOpenForAttempt(t *testing.T) {
	dir := t.TempDir()
	fpath := filepath.Join(dir, "data.txt")
	content := []byte("attempt payload 12345")
	if err := os.WriteFile(fpath, content, 0o600); err != nil {
		t.Fatalf("WriteFile: %v", err)
	}

	// Local plain file, opened twice.
	rbLocal := replayBody{localPath: fpath, rawSize: int64(len(content)), gzipBody: false, replayable: true}
	for i := 0; i < 2; i++ {
		r, size, isGzip, err := rbLocal.openForAttempt(nil)
		if err != nil {
			t.Fatalf("attempt %d: %v", i, err)
		}
		if size != int64(len(content)) || isGzip {
			t.Fatalf("attempt %d: got size=%d isGzip=%v", i, size, isGzip)
		}
		got, err := io.ReadAll(r)
		if c, ok := r.(io.Closer); ok {
			_ = c.Close()
		}
		if err != nil || !bytes.Equal(got, content) {
			t.Fatalf("attempt %d: got %q err=%v", i, got, err)
		}
	}

	// Local gzip file, opened twice.
	rbGzip := replayBody{localPath: fpath, rawSize: int64(len(content)), gzipBody: true, replayable: true}
	for i := 0; i < 2; i++ {
		r, size, isGzip, err := rbGzip.openForAttempt(nil)
		if err != nil {
			t.Fatalf("gzip attempt %d: %v", i, err)
		}
		if size != -1 || !isGzip {
			t.Fatalf("gzip attempt %d: got size=%d isGzip=%v", i, size, isGzip)
		}
		gzr, err := gzip.NewReader(r)
		if err != nil {
			t.Fatalf("gzip.NewReader: %v", err)
		}
		got, err := io.ReadAll(gzr)
		_ = gzr.Close()
		if c, ok := r.(io.Closer); ok {
			_ = c.Close()
		}
		if err != nil || !bytes.Equal(got, content) {
			t.Fatalf("gzip attempt %d: got %q err=%v", i, got, err)
		}
	}

	// Local missing file returns error.
	rbMissing := replayBody{localPath: filepath.Join(dir, "gone.txt"), rawSize: 42, gzipBody: false, replayable: true}
	if _, _, _, err := rbMissing.openForAttempt(nil); err == nil {
		t.Fatalf("expected error for missing local file")
	}

	// In-memory replayable with data.
	mem := replayBody{data: []byte("mem-body"), replayable: true}
	for i := 0; i < 2; i++ {
		r, size, isGzip, err := mem.openForAttempt(nil)
		if err != nil || isGzip || size != int64(len("mem-body")) {
			t.Fatalf("mem attempt %d: size=%d isGzip=%v err=%v", i, size, isGzip, err)
		}
		got, _ := io.ReadAll(r)
		if string(got) != "mem-body" {
			t.Fatalf("mem attempt %d: got %q", i, got)
		}
	}

	// In-memory replayable with empty data.
	empty := replayBody{replayable: true}
	r, size, isGzip, err := empty.openForAttempt(strings.NewReader("ignored"))
	if err != nil || r != nil || size != 0 || isGzip {
		t.Fatalf("empty replayable: r=%v size=%d isGzip=%v err=%v", r, size, isGzip, err)
	}

	// Non-replayable returns fallback with size -2.
	fb := strings.NewReader("fallback-data")
	non := replayBody{replayable: false}
	r, size, isGzip, err = non.openForAttempt(fb)
	if err != nil || r != fb || size != -2 || isGzip {
		t.Fatalf("non-replayable: r=%v size=%d isGzip=%v err=%v", r, size, isGzip, err)
	}
}

func TestIsInternalDevctlHeader(t *testing.T) {
	cases := []struct {
		name string
		want bool
	}{
		{"X-Devctl-Local-Body-File", true},
		{"x-devctl-local-body-file", true},
		{"X-Devctl-Body-Gzip", true},
		{"X-DEVCTL-BODY-GZIP", true},
		{"X-Devctl-Req-Id", false},
		{"X-Devctl-Endpoint", false},
		{"Authorization", false},
		{"Content-Type", false},
	}
	for _, tc := range cases {
		if got := isInternalDevctlHeader(tc.name); got != tc.want {
			t.Errorf("isInternalDevctlHeader(%q) = %v, want %v", tc.name, got, tc.want)
		}
	}
}

func TestCopyRequestHeaders(t *testing.T) {
	src := make(http.Header)
	src.Add("X-Custom", "v1")
	src.Add("X-Custom", "v2")
	src.Set("X-Devctl-Req-Id", "0123456789abcdef")
	src.Set("Content-Type", "application/json")
	src.Set("Connection", "keep-alive")
	src.Set("Transfer-Encoding", "chunked")
	src.Set("Upgrade", "h2c")
	src.Set("x-devctl-local-body-file", "/tmp/secret")
	src.Set("X-DEVCTL-BODY-GZIP", "1")
	src.Set("Authorization", "Bearer old-token")
	src.Set("User-Agent", "old-agent")

	dst := make(http.Header)
	copyRequestHeaders(dst, src, "new-token")

	if got := dst.Values("X-Custom"); !reflect.DeepEqual(got, []string{"v1", "v2"}) {
		t.Errorf("X-Custom = %v, want [v1 v2]", got)
	}
	if got := dst.Get("X-Devctl-Req-Id"); got != "0123456789abcdef" {
		t.Errorf("X-Devctl-Req-Id = %q, want 0123456789abcdef", got)
	}
	if got := dst.Get("Content-Type"); got != "application/json" {
		t.Errorf("Content-Type = %q, want application/json", got)
	}
	for _, stripped := range []string{"Connection", "Transfer-Encoding", "Upgrade", hdrLocalBodyFile, hdrBodyGzip} {
		if got := dst.Get(stripped); got != "" {
			t.Errorf("expected header %q to be stripped, got %q", stripped, got)
		}
	}
	if got := dst.Get("Authorization"); got != "Bearer new-token" {
		t.Errorf("Authorization = %q, want %q", got, "Bearer new-token")
	}
	if got := dst.Get("User-Agent"); got != userAgent {
		t.Errorf("User-Agent = %q, want %q", got, userAgent)
	}
}
