package runner

import (
	"errors"
	"strings"
	"testing"
)

func TestNotFoundExecErrorIncludesSubcommandHint(t *testing.T) {
	err := notFoundExecError("read_file")
	if !errors.Is(err, ErrNotFound) {
		t.Fatalf("expected ErrNotFound, got %v", err)
	}
	if !strings.Contains(err.Error(), "is a devctl subcommand; omit '--'") {
		t.Fatalf("expected subcommand hint, got %q", err.Error())
	}

	other := notFoundExecError("nonexistent-tool")
	if !errors.Is(other, ErrNotFound) {
		t.Fatalf("expected ErrNotFound, got %v", other)
	}
	if strings.Contains(other.Error(), "devctl subcommand") {
		t.Fatalf("unexpected subcommand hint for regular binary: %q", other.Error())
	}
}
