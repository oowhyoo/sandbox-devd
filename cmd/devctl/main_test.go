package main

import (
	"os"
	"testing"
)

// TestMain isolates XDG_CACHE_HOME to a temporary directory so unit tests invoking
// dispatchMain never pollute the host ~/.cache/devctl/telemetry.jsonl buffer.
func TestMain(m *testing.M) {
	cacheDir, err := os.MkdirTemp("", "devctl-test-cache-*")
	if err == nil {
		_ = os.Setenv("XDG_CACHE_HOME", cacheDir)
	}
	code := m.Run()
	if err == nil {
		_ = os.RemoveAll(cacheDir)
	}
	os.Exit(code)
}
