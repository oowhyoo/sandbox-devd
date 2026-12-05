package pathguard_test

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"devd/internal/pathguard"
)

func TestPathGuardContainmentAndProtectedPaths(t *testing.T) {
	fakeHome := t.TempDir()
	extraRoot := t.TempDir()
	outsideDir := t.TempDir()

	guard, err := pathguard.New(fakeHome, []string{fakeHome, extraRoot})
	if err != nil {
		t.Fatalf("new guard: %v", err)
	}

	got, err := guard.ResolveWrite("~/projects/app/src/main.go")
	if err != nil {
		t.Fatalf("expected valid ~/ path, got err: %v", err)
	}
	want := filepath.Join(fakeHome, "projects", "app", "src", "main.go")
	if got != want {
		t.Fatalf("got %q, want %q", got, want)
	}

	rawOutside := "/var/empty/outside-workspace/app"
	if _, err := guard.ResolveRead(rawOutside); !errors.Is(err, pathguard.ErrOutsideRoot) || !strings.Contains(err.Error(), rawOutside) || !strings.Contains(err.Error(), "hint:") {
		t.Fatalf("expected ErrOutsideRoot echoing %q and hint, got %v", rawOutside, err)
	}
	if _, err := guard.ResolveRead(filepath.Join(fakeHome, "..", "..", "etc", "passwd")); !errors.Is(err, pathguard.ErrOutsideRoot) {
		t.Fatalf("expected ErrOutsideRoot on ../ traversal, got %v", err)
	}
	for _, badRel := range []string{"../../escape.txt", "/etc/passwd"} {
		if _, err := guard.ResolveWithinTarget(fakeHome, badRel); !errors.Is(err, pathguard.ErrOutsideRoot) || !strings.Contains(err.Error(), badRel) || !strings.Contains(err.Error(), "hint:") {
			t.Fatalf("expected ResolveWithinTarget error echoing %q and hint, got %v", badRel, err)
		}
	}

	outsideSecret := filepath.Join(outsideDir, "secret.txt")
	_ = os.WriteFile(outsideSecret, []byte("secret"), 0o600)
	escapeLink := filepath.Join(fakeHome, "escape_link")
	if err := os.Symlink(outsideDir, escapeLink); err != nil {
		t.Fatalf("symlink: %v", err)
	}
	if _, err := guard.ResolveRead(filepath.Join(escapeLink, "secret.txt")); !errors.Is(err, pathguard.ErrOutsideRoot) {
		t.Fatalf("expected ErrOutsideRoot on symlink escape read, got %v", err)
	}
	if _, err := guard.ResolveWrite(filepath.Join(escapeLink, "new.txt")); !errors.Is(err, pathguard.ErrOutsideRoot) {
		t.Fatalf("expected ErrOutsideRoot on symlink escape write, got %v", err)
	}

	cfgFile := filepath.Join(fakeHome, ".config", "devd", "config.json")
	if _, err := guard.ResolveRead(cfgFile); !errors.Is(err, pathguard.ErrProtectedPath) {
		t.Fatalf("expected ErrProtectedPath reading config.json, got %v", err)
	}
	if _, err := guard.ResolveWrite(cfgFile); !errors.Is(err, pathguard.ErrProtectedPath) {
		t.Fatalf("expected ErrProtectedPath writing config.json, got %v", err)
	}
	for _, writeOnlyProtected := range []string{
		filepath.Join(fakeHome, ".local", "bin", "devd"),
		filepath.Join(fakeHome, ".config", "systemd", "user", "devd.service"),
	} {
		if _, err := guard.ResolveWrite(writeOnlyProtected); !errors.Is(err, pathguard.ErrProtectedPath) {
			t.Fatalf("expected ErrProtectedPath writing %s, got %v", writeOnlyProtected, err)
		}
	}
}
