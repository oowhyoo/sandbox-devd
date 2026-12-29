package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"reflect"
	"runtime"
	"strings"
	"testing"
	"time"
)

func TestIngressPoolAdditiveMergeAndValidation(t *testing.T) {
	cfg := &ClientConfig{
		BaseURL: "http://127.0.0.1:19443",
		URLs: []string{
			"http://127.0.0.1:19443",
			"https://seed.example.com/devd",
		},
		Token: "tok",
	}

	advertised := []string{
		"HTTPS://seed.example.com/devd/",
		" HTTPS://funnel.tailnet.ts.net/devd/ ",
		"http://insecure-advertised.example.com",
		"https://user:pass@bad.example.com",
		"https://bad.example.com/devd?foo=1",
		"https://bad.example.com/devd#",
		"https://:443/nohost",
		"https://overlong.example.com/" + strings.Repeat("x", 240),
		"https://cdn.example.com:2053/",
	}

	got := buildIngressPool(cfg, advertised)
	want := []IngressEntry{
		{URL: "http://127.0.0.1:19443", Source: ingressSourceSeed},
		{URL: "https://seed.example.com/devd", Source: ingressSourceSeed},
		{URL: "https://funnel.tailnet.ts.net/devd", Source: ingressSourceAdvertised},
		{URL: "https://cdn.example.com:2053", Source: ingressSourceAdvertised},
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("buildIngressPool() = %+v, want %+v", got, want)
	}

	// Empty advertised update never deletes local config.json seed URLs.
	gotAfterEmpty := buildIngressPool(cfg, nil)
	wantSeedsOnly := []IngressEntry{
		{URL: "http://127.0.0.1:19443", Source: ingressSourceSeed},
		{URL: "https://seed.example.com/devd", Source: ingressSourceSeed},
	}
	if !reflect.DeepEqual(gotAfterEmpty, wantSeedsOnly) {
		t.Fatalf("buildIngressPool(nil) = %+v, want %+v", gotAfterEmpty, wantSeedsOnly)
	}
}

func TestIngressPoolAdvertisedCap16AndAtomicCache0600(t *testing.T) {
	sdir := t.TempDir()
	t.Setenv("DEVCTL_STATE_DIR", sdir)

	many := make([]string, 20)
	for i := range many {
		many[i] = "https://edge-" + string(rune('a'+i)) + ".example.com/"
	}
	now := time.Unix(1798500000, 0)
	saved, updated := saveAdvertisedIngressCache(many, now)
	if !updated {
		t.Fatal("expected cache updated=true")
	}
	if len(saved) != 16 {
		t.Fatalf("len(saved) = %d, want 16 cap", len(saved))
	}

	cpath := ingressCachePath()
	info, err := os.Stat(cpath)
	if err != nil {
		t.Fatalf("stat %s: %v", cpath, err)
	}
	if runtime.GOOS != "windows" && info.Mode().Perm() != 0o600 {
		t.Fatalf("cache perm = %04o, want 0600", info.Mode().Perm())
	}

	raw, err := os.ReadFile(cpath)
	if err != nil {
		t.Fatalf("read cache: %v", err)
	}
	var doc ingressCacheDoc
	if err := json.Unmarshal(raw, &doc); err != nil {
		t.Fatalf("unmarshal cache: %v", err)
	}
	if doc.UpdatedAt != now.Unix() || len(doc.URLs) != 16 {
		t.Fatalf("unexpected cache doc: %+v", doc)
	}

	// All-invalid advertised slice must not clobber previously cached valid URLs.
	_, badUpdated := saveAdvertisedIngressCache([]string{"http://bad.local", "not-a-url"}, now.Add(time.Minute))
	if badUpdated {
		t.Fatal("expected badUpdated=false for all-invalid advertised URLs")
	}
	loaded := loadAdvertisedIngressCache()
	if !reflect.DeepEqual(loaded, saved) {
		t.Fatalf("loadAdvertisedIngressCache() = %v, want preserved %v", loaded, saved)
	}

	// Legacy config.json with failover_cooldown_sec continues parsing cleanly.
	cfgFile := filepath.Join(t.TempDir(), "config.json")
	_ = os.WriteFile(cfgFile, []byte(`{"base_url":"https://a.example.com/","fallback_urls":["https://b.example.com/"],"token":"t","failover_cooldown_sec":180}`), 0o600)
	t.Setenv("DEVCTL_CONFIG", cfgFile)
	cfg, err := loadConfig()
	if err != nil {
		t.Fatalf("loadConfig legacy: %v", err)
	}
	pool := loadActiveIngressPool(cfg)
	if len(pool) != 18 {
		t.Fatalf("len(pool) = %d, want 2 seeds + 16 advertised = 18", len(pool))
	}
}
