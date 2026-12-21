package e2e_test

import (
	"os"
	"path/filepath"
	"testing"
)

// TestMain isolates DEVD_AUDIT_LOG and XDG_CACHE_HOME to temporary directories so e2e
// runs never pollute the developer's ~/.local/share/devd/audit.jsonl or ~/.cache/devctl/telemetry.jsonl.
func TestMain(m *testing.M) {
	auditDir, err := os.MkdirTemp("", "devd-e2e-audit-*")
	if err == nil {
		_ = os.Setenv("DEVD_AUDIT_LOG", filepath.Join(auditDir, "audit.jsonl"))
	}
	cacheDir, cacheErr := os.MkdirTemp("", "devd-e2e-cache-*")
	if cacheErr == nil {
		_ = os.Setenv("XDG_CACHE_HOME", cacheDir)
	}
	code := m.Run()
	if err == nil {
		_ = os.RemoveAll(auditDir)
	}
	if cacheErr == nil {
		_ = os.RemoveAll(cacheDir)
	}
	os.Exit(code)
}
