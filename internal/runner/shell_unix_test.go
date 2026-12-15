//go:build !windows

package runner

import (
	"os/exec"
	"testing"
)

func TestPlatformShellCommandDoesNotFailOnSIGPIPE(t *testing.T) {
	prog, args, cleanup, err := platformShellCommand("yes | head -n 1")
	if err != nil {
		t.Fatalf("platformShellCommand: %v", err)
	}
	if cleanup != nil {
		defer cleanup()
	}
	cmd := exec.Command(prog, args...)
	out, err := cmd.CombinedOutput()
	if err != nil {
		t.Fatalf("yes | head -n 1 failed under default shell flags: %v (out=%q)", err, string(out))
	}

	// Still enforces -e so real command failures abort immediately.
	prog2, args2, cleanup2, err := platformShellCommand("false\necho should-not-run")
	if err != nil {
		t.Fatalf("platformShellCommand -e check: %v", err)
	}
	if cleanup2 != nil {
		defer cleanup2()
	}
	out2, err2 := exec.Command(prog2, args2...).CombinedOutput()
	if err2 == nil || string(out2) != "" {
		t.Fatalf("expected -e to abort on false; err=%v out=%q", err2, string(out2))
	}
}
