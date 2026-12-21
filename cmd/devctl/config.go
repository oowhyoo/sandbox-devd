package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

const (
	defaultUserAgent = "Mozilla/5.0 (compatible; Google-Agent; " +
		"+https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"
	idleTimeout         = 300 * time.Second
	keepaliveInterval   = 12 * time.Second
	updateCheckInterval = 5 * time.Minute
	defaultCooldownSec  = 180.0
	maxBufferedRetryLen = 4 << 20
)

var userAgent = resolveUserAgent()

func resolveUserAgent() string {
	if v := os.Getenv("DEVCTL_USER_AGENT"); strings.TrimSpace(v) != "" {
		return strings.TrimSpace(v)
	}
	return defaultUserAgent
}

type ClientConfig struct {
	BaseURL     string
	URLs        []string
	Token       string
	CooldownSec float64
}

type rawConfigJSON struct {
	BaseURL             string   `json:"base_url"`
	FallbackURLs        []string `json:"fallback_urls"`
	Token               string   `json:"token"`
	FailoverCooldownSec *float64 `json:"failover_cooldown_sec"`
}

func configPath() string {
	if v := os.Getenv("DEVCTL_CONFIG"); v != "" {
		return v
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".config", "devctl", "config.json")
}

func stateDir() string {
	if v := os.Getenv("DEVCTL_STATE_DIR"); v != "" {
		return v
	}
	home, _ := os.UserHomeDir()
	return filepath.Join(home, ".cache", "devctl")
}

func tempScopedSockPath(seed string) string {
	uid := os.Getuid()
	if uid < 0 {
		uid = 0
	}
	sum := sha256.Sum256([]byte(seed))
	name := fmt.Sprintf("devctl-%d-%s.sock", uid, hex.EncodeToString(sum[:4]))
	p := filepath.Join(os.TempDir(), name)
	if len(p) <= 106 {
		return p
	}
	return filepath.Join("/tmp", name)
}

func sockPath() string {
	if os.Getenv("DEVCTL_STATE_DIR") != "" {
		p := filepath.Join(stateDir(), "pool.sock")
		if len(p) <= 106 {
			return p
		}
		return tempScopedSockPath(stateDir())
	}
	return tempScopedSockPath(configPath())
}

func endpointCachePath() string {
	return filepath.Join(stateDir(), "endpoint.json")
}

func remoteHomeCachePath() string {
	return filepath.Join(stateDir(), "remote_home.txt")
}

func loadConfig() (*ClientConfig, error) {
	p := configPath()
	raw, err := os.ReadFile(p)
	if err != nil {
		return nil, fmt.Errorf("read config %s: %w (hint: restore from devd bundle or run devd token static)", p, err)
	}
	var doc rawConfigJSON
	if err := json.Unmarshal(raw, &doc); err != nil {
		return nil, fmt.Errorf("parse config %s: %w", p, err)
	}
	base := strings.TrimRight(strings.TrimSpace(doc.BaseURL), "/")
	tok := strings.TrimSpace(doc.Token)
	if base == "" || tok == "" {
		return nil, fmt.Errorf("invalid config in %s: base_url and token required", p)
	}
	urls := normalizeURLs(base, doc.FallbackURLs)
	cd := resolveCooldownSec(doc.FailoverCooldownSec)
	return &ClientConfig{BaseURL: base, URLs: urls, Token: tok, CooldownSec: cd}, nil
}

func normalizeURLs(base string, fallbacks []string) []string {
	urls := []string{base}
	seen := map[string]bool{base: true}
	for _, item := range fallbacks {
		u := strings.TrimRight(strings.TrimSpace(item), "/")
		if u != "" && !seen[u] {
			seen[u] = true
			urls = append(urls, u)
		}
	}
	return urls
}

func resolveCooldownSec(cfgVal *float64) float64 {
	if env := os.Getenv("DEVCTL_FAILOVER_COOLDOWN_SEC"); env != "" {
		if parsed, err := strconv.ParseFloat(env, 64); err == nil && parsed >= 0 {
			return parsed
		}
	}
	if cfgVal != nil && *cfgVal >= 0 {
		return *cfgVal
	}
	return defaultCooldownSec
}

type endpointCacheDoc struct {
	URL   string  `json:"url"`
	Until float64 `json:"until"`
}

func orderedEndpoints(cfg *ClientConfig) []string {
	if len(cfg.URLs) <= 1 {
		return append([]string(nil), cfg.URLs...)
	}
	raw, err := os.ReadFile(endpointCachePath())
	if err != nil {
		return append([]string(nil), cfg.URLs...)
	}
	var doc endpointCacheDoc
	nowSec := float64(time.Now().UnixNano()) / 1e9
	if json.Unmarshal(raw, &doc) != nil || doc.URL == "" || nowSec >= doc.Until {
		return append([]string(nil), cfg.URLs...)
	}
	return promoteEndpoint(cfg.URLs, doc.URL)
}

func promoteEndpoint(urls []string, active string) []string {
	found := false
	for _, u := range urls {
		if u == active {
			found = true
			break
		}
	}
	if !found {
		return append([]string(nil), urls...)
	}
	out := make([]string, 0, len(urls))
	out = append(out, active)
	for _, u := range urls {
		if u != active {
			out = append(out, u)
		}
	}
	return out
}

func writeFileAtomic(path string, data []byte, perm os.FileMode) {
	dir := filepath.Dir(path)
	if os.MkdirAll(dir, 0o700) != nil {
		return
	}
	_ = os.Chmod(dir, 0o700)
	tmp, err := os.CreateTemp(dir, ".devctl-state-*")
	if err != nil {
		return
	}
	tmpName := tmp.Name()
	_, werr := tmp.Write(data)
	cerr := tmp.Close()
	if werr != nil || cerr != nil {
		_ = os.Remove(tmpName)
		return
	}
	_ = os.Chmod(tmpName, perm)
	if os.Rename(tmpName, path) != nil {
		_ = os.Remove(tmpName)
	}
}

func recordActiveEndpoint(cfg *ClientConfig, url string) {
	if len(cfg.URLs) <= 1 {
		return
	}
	cpath := endpointCachePath()
	if url == cfg.BaseURL {
		_ = os.Remove(cpath)
		return
	}
	until := float64(time.Now().UnixNano())/1e9 + cfg.CooldownSec
	if raw, err := json.Marshal(endpointCacheDoc{URL: url, Until: until}); err == nil {
		writeFileAtomic(cpath, raw, 0o600)
	}
}

func saveRemoteHome(cwd string) {
	if cwd == "" {
		return
	}
	writeFileAtomic(remoteHomeCachePath(), []byte(cwd), 0o600)
}

func normalizeRemotePath(raw string) string {
	if os.Getenv("DEVCTL_AUTO_TILDE") == "0" || !strings.HasPrefix(raw, "/") {
		return raw
	}
	rHomeBytes, err := os.ReadFile(remoteHomeCachePath())
	rHome := strings.TrimRight(strings.TrimSpace(string(rHomeBytes)), "/")
	if err == nil && rHome != "" && (raw == rHome || strings.HasPrefix(raw, rHome+"/")) {
		return raw
	}
	lHome, lErr := os.UserHomeDir()
	lHome = strings.TrimRight(strings.TrimSpace(lHome), "/")
	if lErr != nil || lHome == "" || lHome == "/" || lHome == rHome {
		return raw
	}
	if raw == lHome {
		markInvocationAutoTilde()
		return "~"
	}
	if strings.HasPrefix(raw, lHome+"/") {
		markInvocationAutoTilde()
		return "~/" + strings.TrimPrefix(raw, lHome+"/")
	}
	return raw
}

func normalizeRemoteArgvToken(raw string) string {
	p := normalizeRemotePath(raw)
	if p == raw {
		return raw
	}
	rHomeBytes, err := os.ReadFile(remoteHomeCachePath())
	rHome := strings.TrimRight(strings.TrimSpace(string(rHomeBytes)), "/")
	if err != nil || rHome == "" {
		return p
	}
	if p == "~" {
		return rHome
	}
	if strings.HasPrefix(p, "~/") {
		return rHome + p[1:]
	}
	return p
}

func resolveRemoteWithCWD(cwd, raw string) string {
	p := normalizeRemotePath(raw)
	cwd = strings.TrimSpace(cwd)
	if cwd == "" || isAbsOrTildeRemotePath(p) {
		return p
	}
	base := strings.TrimRight(normalizeRemotePath(cwd), "/\\")
	if base == "" {
		return p
	}
	return base + "/" + strings.TrimLeft(p, "/\\")
}

func isAbsOrTildeRemotePath(p string) bool {
	if p == "" {
		return false
	}
	if strings.HasPrefix(p, "/") || strings.HasPrefix(p, "\\") || p == "~" || strings.HasPrefix(p, "~/") || strings.HasPrefix(p, "~\\") {
		return true
	}
	return len(p) >= 2 && p[1] == ':' && ((p[0] >= 'a' && p[0] <= 'z') || (p[0] >= 'A' && p[0] <= 'Z'))
}

func sha256File(path string) (string, int64, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", 0, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return "", 0, err
	}
	if info.IsDir() {
		return "", 0, errors.New("cannot hash directory")
	}
	h := sha256.New()
	buf := make([]byte, 64*1024)
	var total int64
	for {
		n, rerr := f.Read(buf)
		if n > 0 {
			_, _ = h.Write(buf[:n])
			total += int64(n)
		}
		if rerr != nil {
			if errors.Is(rerr, io.EOF) {
				break
			}
			return "", 0, rerr
		}
	}
	return hex.EncodeToString(h.Sum(nil)), total, nil
}
