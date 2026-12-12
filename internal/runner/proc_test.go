package runner

import (
	"os"
	"path/filepath"
	"slices"
	"testing"
)

func TestBuildEnvRipgrepConfigInjection(t *testing.T) {
	home := t.TempDir()

	// 1. Without ~/.config/ripgreprc, RIPGREP_CONFIG_PATH must not be set.
	envAbsent := BuildEnv(home, nil)
	for _, kv := range envAbsent {
		if len(kv) >= 20 && kv[:20] == "RIPGREP_CONFIG_PATH=" {
			t.Fatalf("unexpected RIPGREP_CONFIG_PATH when file absent: %s", kv)
		}
	}

	// 2. With ~/.config/ripgreprc present, RIPGREP_CONFIG_PATH is auto-injected.
	cfgDir := filepath.Join(home, ".config")
	if err := os.MkdirAll(cfgDir, 0o755); err != nil {
		t.Fatal(err)
	}
	rgCfg := filepath.Join(cfgDir, "ripgreprc")
	if err := os.WriteFile(rgCfg, []byte("--max-columns=240\n--max-columns-preview\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	envPresent := BuildEnv(home, nil)
	want := "RIPGREP_CONFIG_PATH=" + rgCfg
	if !slices.Contains(envPresent, want) {
		t.Fatalf("expected %q in BuildEnv, got %v", want, envPresent)
	}

	// 3. Explicit spec.Env override takes precedence.
	envOverride := BuildEnv(home, map[string]string{"RIPGREP_CONFIG_PATH": "/custom/rg"})
	if !slices.Contains(envOverride, "RIPGREP_CONFIG_PATH=/custom/rg") {
		t.Fatalf("expected override to win, got %v", envOverride)
	}
}
