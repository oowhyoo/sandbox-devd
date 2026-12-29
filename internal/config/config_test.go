package config

import (
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestGenerateSecretHex(t *testing.T) {
	first, err := GenerateSecretHex()
	if err != nil {
		t.Fatalf("first GenerateSecretHex() error = %v", err)
	}
	if len(first) != 64 {
		t.Fatalf("len(first) = %d, want 64", len(first))
	}
	decoded, err := hex.DecodeString(first)
	if err != nil {
		t.Fatalf("first secret is not valid hex: %v", err)
	}
	if len(decoded) != 32 {
		t.Fatalf("decoded length = %d bytes, want 32", len(decoded))
	}

	second, err := GenerateSecretHex()
	if err != nil {
		t.Fatalf("second GenerateSecretHex() error = %v", err)
	}
	if len(second) != 64 {
		t.Fatalf("len(second) = %d, want 64", len(second))
	}
	if _, err := hex.DecodeString(second); err != nil {
		t.Fatalf("second secret is not valid hex: %v", err)
	}
	if first == second {
		t.Fatalf("expected distinct secrets across calls, got identical %q", first)
	}
}

func TestInit(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "nested", "config.json")

	cfg, err := Init(path)
	if err != nil {
		t.Fatalf("Init(%q) error = %v", path, err)
	}
	if cfg.Listen != DefaultListen {
		t.Errorf("cfg.Listen = %q, want %q", cfg.Listen, DefaultListen)
	}
	if len(cfg.AllowedRoots) == 0 {
		t.Errorf("cfg.AllowedRoots is empty, want non-empty")
	}
	if len(cfg.HMACSecretHex) != 64 {
		t.Errorf("len(cfg.HMACSecretHex) = %d, want 64", len(cfg.HMACSecretHex))
	}

	info, err := os.Stat(path)
	if err != nil {
		t.Fatalf("stat(%q) error = %v", path, err)
	}
	if runtime.GOOS != "windows" {
		if got := info.Mode().Perm(); got != 0o600 {
			t.Errorf("config file perm = %04o, want 0600", got)
		}
	}

	loaded, err := Load(path, false)
	if err != nil {
		t.Fatalf("Load(%q, false) after Init error = %v", path, err)
	}
	if loaded.Listen != DefaultListen {
		t.Errorf("loaded.Listen = %q, want %q", loaded.Listen, DefaultListen)
	}
	if loaded.HMACSecretHex != cfg.HMACSecretHex {
		t.Errorf("loaded.HMACSecretHex mismatch")
	}
	if len(loaded.AllowedRoots) == 0 {
		t.Errorf("loaded.AllowedRoots is empty, want non-empty")
	}
}

func TestLoadRejectsInvalidConfigs(t *testing.T) {
	validSecret, err := GenerateSecretHex()
	if err != nil {
		t.Fatalf("GenerateSecretHex() error = %v", err)
	}

	writeRaw := func(t *testing.T, name string, data []byte, perm os.FileMode) string {
		t.Helper()
		p := filepath.Join(t.TempDir(), name)
		if err := os.WriteFile(p, data, perm); err != nil {
			t.Fatalf("write %q: %v", p, err)
		}
		if err := os.Chmod(p, perm); err != nil {
			t.Fatalf("chmod %q: %v", p, err)
		}
		return p
	}

	mustMarshal := func(t *testing.T, cfg Config) []byte {
		t.Helper()
		b, err := json.Marshal(cfg)
		if err != nil {
			t.Fatalf("marshal config: %v", err)
		}
		return b
	}

	t.Run("missing file", func(t *testing.T) {
		p := filepath.Join(t.TempDir(), "does-not-exist.json")
		if _, err := Load(p, false); err == nil {
			t.Fatal("expected error for missing file, got nil")
		}
	})

	t.Run("overly open permissions 0644", func(t *testing.T) {
		if runtime.GOOS == "windows" {
			return
		}
		data := mustMarshal(t, Config{
			Listen:        DefaultListen,
			HMACSecretHex: validSecret,
			AllowedRoots:  []string{t.TempDir()},
		})
		p := writeRaw(t, "open.json", data, 0o644)
		_, err := Load(p, false)
		if err == nil {
			t.Fatal("expected error for 0644 permissions, got nil")
		}
		if !strings.Contains(err.Error(), "too open") {
			t.Errorf("unexpected error message: %v", err)
		}
	})

	t.Run("invalid JSON", func(t *testing.T) {
		p := writeRaw(t, "bad.json", []byte("{not valid json"), 0o600)
		_, err := Load(p, false)
		if err == nil {
			t.Fatal("expected error for invalid JSON, got nil")
		}
		if !strings.Contains(err.Error(), "parse config") {
			t.Errorf("unexpected error message: %v", err)
		}
	})

	t.Run("bad hmac_secret_hex length", func(t *testing.T) {
		cases := []struct {
			name   string
			secret string
		}{
			{"empty", ""},
			{"too short", strings.Repeat("a", 62)},
			{"too long", strings.Repeat("a", 66)},
			{"non-hex", strings.Repeat("z", 64)},
		}
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				data := mustMarshal(t, Config{
					Listen:        DefaultListen,
					HMACSecretHex: tc.secret,
					AllowedRoots:  []string{t.TempDir()},
				})
				p := writeRaw(t, "bad-secret.json", data, 0o600)
				_, err := Load(p, false)
				if err == nil {
					t.Fatalf("expected error for secret %q, got nil", tc.secret)
				}
				if !strings.Contains(err.Error(), "hmac_secret_hex") {
					t.Errorf("unexpected error message: %v", err)
				}
			})
		}
	})

	t.Run("empty allowed_roots", func(t *testing.T) {
		cases := []struct {
			name  string
			roots []string
		}{
			{"nil", nil},
			{"empty slice", []string{}},
		}
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				data := mustMarshal(t, Config{
					Listen:        DefaultListen,
					HMACSecretHex: validSecret,
					AllowedRoots:  tc.roots,
				})
				p := writeRaw(t, "empty-roots.json", data, 0o600)
				_, err := Load(p, false)
				if err == nil {
					t.Fatal("expected error for empty allowed_roots, got nil")
				}
				if !strings.Contains(err.Error(), "allowed_roots") {
					t.Errorf("unexpected error message: %v", err)
				}
			})
		}
	})
}

func TestValidateAndListenAddr(t *testing.T) {
	validSecret, err := GenerateSecretHex()
	if err != nil {
		t.Fatalf("GenerateSecretHex() error = %v", err)
	}
	roots := []string{t.TempDir()}

	tests := []struct {
		name             string
		addr             string
		allowNonLoopback bool
		wantErr          bool
	}{
		{"ipv4 loopback", "127.0.0.1:19443", false, false},
		{"ipv4 loopback other", "127.0.0.2:8080", false, false},
		{"ipv6 loopback", "[::1]:19443", false, false},
		{"localhost", "localhost:19443", false, false},
		{"wildcard ipv4 rejected", "0.0.0.0:19443", false, true},
		{"wildcard ipv4 allowed", "0.0.0.0:19443", true, false},
		{"wildcard ipv6 rejected", "[::]:19443", false, true},
		{"wildcard ipv6 allowed", "[::]:19443", true, false},
		{"lan ipv4 rejected", "192.168.1.10:19443", false, true},
		{"lan ipv4 allowed", "192.168.1.10:19443", true, false},
		{"public hostname rejected", "example.com:19443", false, true},
		{"public hostname allowed", "example.com:19443", true, false},
		{"missing port", "127.0.0.1", false, true},
		{"missing port allowed non-loopback", "0.0.0.0", true, true},
		{"empty addr", "", false, true},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			errDirect := validateListenAddr(tc.addr, tc.allowNonLoopback)
			if (errDirect != nil) != tc.wantErr {
				t.Errorf("validateListenAddr(%q, %v) err = %v, wantErr %v", tc.addr, tc.allowNonLoopback, errDirect, tc.wantErr)
			}

			cfg := &Config{
				Listen:        tc.addr,
				HMACSecretHex: validSecret,
				AllowedRoots:  roots,
			}
			errValidate := Validate(cfg, tc.allowNonLoopback)
			if (errValidate != nil) != tc.wantErr {
				t.Errorf("Validate(%q, %v) err = %v, wantErr %v", tc.addr, tc.allowNonLoopback, errValidate, tc.wantErr)
			}
		})
	}
}

func TestValidateIngressURLs(t *testing.T) {
	validSecret, err := GenerateSecretHex()
	if err != nil {
		t.Fatalf("GenerateSecretHex() error = %v", err)
	}
	roots := []string{t.TempDir()}

	t.Run("normalizes valid https ingress_urls and omits when empty", func(t *testing.T) {
		emptyCfg := &Config{Listen: DefaultListen, HMACSecretHex: validSecret, AllowedRoots: roots}
		if err := Validate(emptyCfg, false); err != nil {
			t.Fatalf("Validate(empty ingress_urls) err = %v", err)
		}
		rawEmpty, _ := json.Marshal(emptyCfg)
		if strings.Contains(string(rawEmpty), "ingress_urls") {
			t.Fatalf("expected ingress_urls omitted when empty, got %s", string(rawEmpty))
		}

		cfg := &Config{
			Listen:        DefaultListen,
			HMACSecretHex: validSecret,
			AllowedRoots:  roots,
			IngressURLs: []string{
				" HTTPS://node.tailnet.ts.net/devd/ ",
				"https://edge.example.com:2053/",
				"https://node.tailnet.ts.net/devd",
			},
		}
		if err := Validate(cfg, false); err != nil {
			t.Fatalf("Validate(valid ingress_urls) err = %v", err)
		}
		want := []string{"https://node.tailnet.ts.net/devd", "https://edge.example.com:2053"}
		if len(cfg.IngressURLs) != len(want) || cfg.IngressURLs[0] != want[0] || cfg.IngressURLs[1] != want[1] {
			t.Fatalf("normalized IngressURLs = %v, want %v", cfg.IngressURLs, want)
		}
	})

	badCases := []struct {
		name string
		urls []string
	}{
		{"http scheme rejected", []string{"http://edge.example.com"}},
		{"http loopback rejected", []string{"http://127.0.0.1:19443"}},
		{"empty entry", []string{""}},
		{"missing host", []string{"https:///devd"}},
		{"port without host", []string{"https://:443/devd"}},
		{"opaque url", []string{"https:edge.example.com"}},
		{"userinfo forbidden", []string{"https://user:pass@edge.example.com"}},
		{"query forbidden", []string{"https://edge.example.com/devd?x=1"}},
		{"bare question mark forbidden", []string{"https://edge.example.com/devd?"}},
		{"fragment forbidden", []string{"https://edge.example.com/devd#frag"}},
		{"bare hash forbidden", []string{"https://edge.example.com/devd#"}},
		{"exceeds 256 bytes", []string{"https://edge.example.com/" + strings.Repeat("a", 240)}},
		{"exceeds 16 unique entries", func() []string {
			out := make([]string, 17)
			for i := range out {
				out[i] = "https://edge-" + string(rune('a'+i)) + ".example.com"
			}
			return out
		}()},
	}
	for _, tc := range badCases {
		t.Run(tc.name, func(t *testing.T) {
			cfg := &Config{
				Listen:        DefaultListen,
				HMACSecretHex: validSecret,
				AllowedRoots:  roots,
				IngressURLs:   tc.urls,
			}
			if err := Validate(cfg, false); err == nil {
				t.Fatalf("expected error for %s (%v), got nil", tc.name, tc.urls)
			}
		})
	}
}
