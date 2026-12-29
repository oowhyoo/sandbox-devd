package main

import (
	"encoding/json"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

const (
	ingressSourceSeed       = "seed"
	ingressSourceAdvertised = "advertised"
	maxAdvertisedIngress    = 16
	maxAdvertisedURLLen     = 256
)

type IngressEntry struct {
	URL    string `json:"url"`
	Source string `json:"source"`
}

type ingressCacheDoc struct {
	URLs      []string `json:"urls"`
	UpdatedAt int64    `json:"updated_at"`
}

func ingressCachePath() string {
	return filepath.Join(stateDir(), "ingress_cache.json")
}

func normalizeSeedURL(raw string) string {
	s := strings.TrimRight(strings.TrimSpace(raw), "/")
	if len(s) >= 8 && strings.EqualFold(s[:8], "https://") {
		return "https://" + s[8:]
	}
	if len(s) >= 7 && strings.EqualFold(s[:7], "http://") {
		return "http://" + s[7:]
	}
	return s
}

func isSafeAdvertisedPrefix(s string) bool {
	if len(s) < len("https://") || len(s) > maxAdvertisedURLLen {
		return false
	}
	if !strings.EqualFold(s[:8], "https://") {
		return false
	}
	return !strings.ContainsAny(s, " \t\r\n?#")
}

func normalizeAdvertisedHTTPS(raw string) (string, bool) {
	s := strings.TrimSpace(raw)
	if !isSafeAdvertisedPrefix(s) {
		return "", false
	}
	u, err := url.Parse(s)
	if err != nil || u.Opaque != "" || u.User != nil {
		return "", false
	}
	if u.Host == "" || u.Hostname() == "" {
		return "", false
	}
	u.Scheme = "https"
	u.Path = strings.TrimRight(u.Path, "/")
	u.RawPath = ""
	norm := u.String()
	if len(norm) > maxAdvertisedURLLen {
		return "", false
	}
	return norm, true
}

func filterAdvertisedURLs(raw []string) []string {
	if len(raw) == 0 {
		return nil
	}
	seen := make(map[string]bool, len(raw))
	out := make([]string, 0, min(len(raw), maxAdvertisedIngress))
	for _, item := range raw {
		norm, ok := normalizeAdvertisedHTTPS(item)
		if !ok || seen[norm] {
			continue
		}
		seen[norm] = true
		out = append(out, norm)
		if len(out) >= maxAdvertisedIngress {
			break
		}
	}
	return out
}

func saveAdvertisedIngressCache(raw []string, now time.Time) ([]string, bool) {
	valid := filterAdvertisedURLs(raw)
	if len(valid) == 0 {
		return nil, false
	}
	doc := ingressCacheDoc{
		URLs:      valid,
		UpdatedAt: now.Unix(),
	}
	data, err := json.Marshal(doc)
	if err != nil {
		return valid, false
	}
	writeFileAtomic(ingressCachePath(), data, 0o600)
	return valid, true
}

func loadAdvertisedIngressCache() []string {
	raw, err := os.ReadFile(ingressCachePath())
	if err != nil {
		return nil
	}
	var doc ingressCacheDoc
	if json.Unmarshal(raw, &doc) != nil {
		return nil
	}
	return filterAdvertisedURLs(doc.URLs)
}

func buildIngressPool(cfg *ClientConfig, advertised []string) []IngressEntry {
	if cfg == nil {
		return nil
	}
	seeds := cfg.URLs
	if len(seeds) == 0 && cfg.BaseURL != "" {
		seeds = []string{cfg.BaseURL}
	}
	seen := make(map[string]bool, len(seeds)+len(advertised))
	out := make([]IngressEntry, 0, len(seeds)+len(advertised))
	for _, seed := range seeds {
		norm := normalizeSeedURL(seed)
		if norm == "" || seen[norm] {
			continue
		}
		seen[norm] = true
		out = append(out, IngressEntry{URL: norm, Source: ingressSourceSeed})
	}
	for _, adv := range filterAdvertisedURLs(advertised) {
		if seen[adv] {
			continue
		}
		seen[adv] = true
		out = append(out, IngressEntry{URL: adv, Source: ingressSourceAdvertised})
	}
	return out
}

func loadActiveIngressPool(cfg *ClientConfig) []IngressEntry {
	return buildIngressPool(cfg, loadAdvertisedIngressCache())
}

func ingestHealthAdvertisedIngress(rawHealthJSON []byte) ([]string, bool) {
	if len(rawHealthJSON) == 0 {
		return nil, false
	}
	var doc struct {
		IngressURLs []string `json:"ingress_urls"`
	}
	if json.Unmarshal(rawHealthJSON, &doc) != nil || len(doc.IngressURLs) == 0 {
		return nil, false
	}
	return saveAdvertisedIngressCache(doc.IngressURLs, time.Now())
}
