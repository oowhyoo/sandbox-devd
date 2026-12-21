package e2e_test

import (
	"os"
	"path/filepath"
	"testing"
)

// TestMain isolates DEVD_AUDIT_LOG to a temporary path so e2e servers that do not
// override HOME never pollute the developer's production ~/.local/share/devd/audit.jsonl.
func TestMain(m *testing.M) {
	tmpDir, err := os.MkdirTemp("", "devd-e2e-audit-*")
	if err == nil {
		_ = os.Setenv("DEVD_AUDIT_LOG", filepath.Join(tmpDir, "audit.jsonl"))
		defer os.RemoveAll(tmpDir)
	}
	os.Exit(m.Run())
}
