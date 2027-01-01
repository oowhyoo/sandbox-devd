package main

import (
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func waitForPoolPing(t *testing.T, timeout time.Duration) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if pingPoolDaemon(200 * time.Millisecond) {
			return
		}
		time.Sleep(5 * time.Millisecond)
	}
	t.Fatalf("pool daemon did not become ready within %v (sock=%s)", timeout, sockPath())
}

func TestPoolDaemonStopDoesNotUnlinkReplacementSocket(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
	}))
	defer upstream.Close()

	cfgPath := filepath.Join(t.TempDir(), "client.json")
	raw, _ := json.Marshal(map[string]any{"base_url": upstream.URL, "token": "tok-test"})
	if err := os.WriteFile(cfgPath, raw, 0o600); err != nil {
		t.Fatalf("write config: %v", err)
	}
	stateDir := t.TempDir()
	t.Setenv("DEVCTL_CONFIG", cfgPath)
	t.Setenv("DEVCTL_STATE_DIR", stateDir)
	t.Setenv("DEVCTL_NO_SELF_UPDATE", "1")
	t.Cleanup(func() { _ = stopPoolDaemon() })

	for i := 0; i < 15; i++ {
		d1Done := make(chan int, 1)
		go func() { d1Done <- runPoolDaemon() }()
		waitForPoolPing(t, 2*time.Second)

		// Warm an upstream client so closeAll() exercises real teardown work.
		status, _, _, err := poolJSONRequestWithOp(http.MethodGet, "/v1/health", nil, "")
		if err != nil || status != http.StatusOK {
			t.Fatalf("iter %d: warmup health failed: status=%d err=%v", i, status, err)
		}

		_ = stopPoolDaemon()
		if _, err := os.Stat(sockPath()); !os.IsNotExist(err) {
			t.Fatalf("iter %d: expected /_daemon/stop to unlink socket before returning, got err=%v", i, err)
		}

		d2Done := make(chan int, 1)
		go func() { d2Done <- runPoolDaemon() }()
		waitForPoolPing(t, 2*time.Second)

		select {
		case <-d1Done:
		case <-time.After(2 * time.Second):
			t.Fatalf("iter %d: old daemon did not exit", i)
		}

		if _, err := os.Stat(sockPath()); err != nil {
			t.Fatalf("iter %d: replacement pool socket was unlinked by exiting daemon: %v", i, err)
		}
		if !pingPoolDaemon(500 * time.Millisecond) {
			t.Fatalf("iter %d: replacement pool daemon unreachable after old daemon exit", i)
		}

		_ = stopPoolDaemon()
		select {
		case <-d2Done:
		case <-time.After(2 * time.Second):
			t.Fatalf("iter %d: replacement daemon did not exit", i)
		}
	}
}

func TestPoolDaemonUnlinkOncePreventsInodeReuseClobber(t *testing.T) {
	spath := filepath.Join(t.TempDir(), "pool.sock")
	ln1, err := net.Listen("unix", spath)
	if err != nil {
		t.Fatalf("listen 1: %v", err)
	}
	if ul, ok := ln1.(*net.UnixListener); ok {
		ul.SetUnlinkOnClose(false)
	}
	info1, err := os.Stat(spath)
	if err != nil {
		_ = ln1.Close()
		t.Fatalf("stat 1: %v", err)
	}

	d := &poolDaemon{sockFile: spath, sockInfo: info1}
	// First unlink runs while ln1 is open (inode pinned), then ln1 closes.
	d.unlinkOwnSocket()
	if _, err := os.Stat(spath); !os.IsNotExist(err) {
		_ = ln1.Close()
		t.Fatalf("expected socket removed on first unlink, err=%v", err)
	}
	_ = ln1.Close()

	// Replacement daemon binds the same path (which may reuse the exact freed inode on ext4).
	ln2, err := net.Listen("unix", spath)
	if err != nil {
		t.Fatalf("listen 2: %v", err)
	}
	defer ln2.Close()

	// Subsequent closeServer/unlinkOwnSocket on the old daemon must never unlink ln2's socket.
	d.closeServer()
	if _, err := os.Stat(spath); err != nil {
		t.Fatalf("replacement socket was clobbered after inode reuse: %v", err)
	}
}
