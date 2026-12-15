package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestRepoHarnessGates(t *testing.T) {
	origDir, err := os.Getwd()
	if err != nil {
		t.Fatalf("getwd: %v", err)
	}
	repoRoot := filepath.Clean(filepath.Join(origDir, "..", ".."))
	if err := os.Chdir(repoRoot); err != nil {
		t.Fatalf("chdir repo root %s: %v", repoRoot, err)
	}
	t.Cleanup(func() {
		_ = os.Chdir(origDir)
	})

	warns, errs := runAllChecks(".")
	for _, w := range warns {
		t.Logf("WARN: %s", w)
	}
	if len(errs) > 0 {
		t.Fatalf("harnesscheck failed:\n%s\n%s", strings.Join(errs, "\n"), refactorHint)
	}
}
