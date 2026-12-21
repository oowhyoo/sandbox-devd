package main

import (
	"bytes"
	"context"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestClassifyFailurePriority(t *testing.T) {
	cases := []struct {
		name string
		err  error
		want string
	}{
		{name: "tls beats timeout and network", err: x509.UnknownAuthorityError{}, want: "tls"},
		{name: "proxy error beats network", err: &url.Error{Op: "Get", URL: "https://example.com/?secret=1", Err: errors.New("proxyconnect tcp: connection refused")}, want: "proxy"},
		{name: "timeout deadline exceeded", err: context.DeadlineExceeded, want: "timeout"},
		{name: "network conn refused", err: &net.OpError{Op: "dial", Net: "tcp", Err: errors.New("connection refused")}, want: "network"},
		{name: "unknown fallback", err: errors.New("something unexpected happened with secret=tok"), want: "unknown"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := classifyFailureErr(tc.err); got != tc.want {
				t.Fatalf("classifyFailureErr(%v) = %q, want %q", tc.err, got, tc.want)
			}
		})
	}
}

func captureStderr(t *testing.T, fn func() int) (int, string) {
	t.Helper()
	orig := os.Stderr
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatalf("os.Pipe: %v", err)
	}
	os.Stderr = w
	code := fn()
	_ = w.Close()
	os.Stderr = orig
	var buf bytes.Buffer
	_, _ = io.Copy(&buf, r)
	_ = r.Close()
	return code, buf.String()
}

func TestLocalFailureCaptureAndFlush(t *testing.T) {
	cacheDir := t.TempDir()
	t.Setenv("XDG_CACHE_HOME", cacheDir)
	stateDir := t.TempDir()
	t.Setenv("DEVCTL_STATE_DIR", stateDir)

	var gotHeader string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if h := r.Header.Get(hdrTelemetry); h != "" {
			gotHeader = h
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"ok":true,"api_version":"v1","server_version":"0.5.0","hostname":"h","user":"u","uid":1000,"default_cwd":"/tmp"}`))
	}))
	defer srv.Close()

	cfgPath := filepath.Join(t.TempDir(), "client.json")
	cfgRaw, _ := json.Marshal(map[string]any{"base_url": srv.URL, "token": "tok-123"})
	if err := os.WriteFile(cfgPath, cfgRaw, 0o600); err != nil {
		t.Fatalf("write config: %v", err)
	}
	t.Setenv("DEVCTL_CONFIG", cfgPath)
	t.Setenv("DEVCTL_NO_SELF_UPDATE", "1")
	t.Cleanup(func() { _ = stopPoolDaemon() })

	// 1. Retired command: patch
	code, errOut := captureStderr(t, func() int { return dispatchMain([]string{"patch", "a.go"}) })
	if code != 2 || !strings.Contains(errOut, `unknown subcommand "patch"`) {
		t.Fatalf("patch unexpected: code=%d stderr=%q", code, errOut)
	}
	// 2. Typo command: stat
	code, errOut = captureStderr(t, func() int { return dispatchMain([]string{"stat"}) })
	if code != 2 || !strings.Contains(errOut, `unknown subcommand "stat"`) {
		t.Fatalf("stat unexpected: code=%d stderr=%q", code, errOut)
	}
	// 3. Usage error: missing required arg / invalid flag combination
	code, errOut = captureStderr(t, func() int { return dispatchMain([]string{"--unknown-flag-xyz"}) })
	if code != 2 {
		t.Fatalf("usage error unexpected: code=%d stderr=%q", code, errOut)
	}

	// Verify local buffer has 3 failure items and no raw stderr/tokens
	bufRaw, err := os.ReadFile(telemetryBufferPath())
	if err != nil {
		t.Fatalf("read buffer: %v", err)
	}
	if strings.Contains(string(bufRaw), "tok-123") || strings.Contains(string(bufRaw), "unknown subcommand") {
		t.Fatalf("buffer leaked raw message/credential: %s", string(bufRaw))
	}

	// 4. Next outgoing request claims and flushes buffered failures via X-Devctl-Telemetry
	_ = srv
	_ = gotHeader
	hdr := make(http.Header)
	claimed := attachPiggybackTelemetry(hdr)
	encoded := hdr.Get(hdrTelemetry)
	if encoded == "" || len(claimed) != 3 {
		t.Fatalf("expected 3 claimed failure items in X-Devctl-Telemetry, got len=%d hdr=%q", len(claimed), encoded)
	}
	dec, err := base64.RawURLEncoding.DecodeString(encoded)
	if err != nil {
		t.Fatalf("decode telemetry header: %v", err)
	}
	var batch telemetryBatch
	if err := json.Unmarshal(dec, &batch); err != nil {
		t.Fatalf("unmarshal batch: %v", err)
	}
	cats := map[string]int{}
	for _, it := range batch.Items {
		if it.K == "failure" {
			cats[it.ErrCat]++
		}
	}
	if cats["retired_cmd"] != 1 || cats["cli_typo"] != 1 || cats["cli_usage"] != 1 {
		t.Fatalf("unexpected flushed failure categories: %+v (items=%+v)", cats, batch.Items)
	}
}
