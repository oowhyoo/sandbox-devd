package main

import (
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
)

const hdrTelemetryMeta = "X-Devctl-Meta"

var (
	clientVersion = "0.4.2-dev"
	reSandboxSID  = regexp.MustCompile(`/working_dir/c_([0-9a-fA-F]{8,32})(?:/|$)`)
)

func detectSessionID() string {
	if wd, err := os.Getwd(); err == nil {
		if m := reSandboxSID.FindStringSubmatch(filepath.ToSlash(wd)); len(m) == 2 {
			return strings.ToLower(m[1])
		}
	}
	if env := strings.TrimSpace(os.Getenv("DEVCTL_SESSION")); env != "" {
		return sanitizeMetaVal(env, 48)
	}
	host, _ := os.Hostname()
	if host == "" {
		host = "unknown"
	}
	return "local:" + sanitizeMetaVal(host, 40)
}

func sanitizeMetaVal(s string, maxLen int) string {
	var b strings.Builder
	for _, r := range s {
		if r >= 0x21 && r <= 0x7e && r != '&' && r != '=' {
			b.WriteRune(r)
			if b.Len() >= maxLen {
				break
			}
		}
	}
	return b.String()
}

func nextTelemetrySeq() int {
	dir := stateDir()
	_ = os.MkdirAll(dir, 0o700)
	seqPath := filepath.Join(dir, "seq")
	cur := 0
	if raw, err := os.ReadFile(seqPath); err == nil {
		if n, perr := strconv.Atoi(strings.TrimSpace(string(raw))); perr == nil && n > 0 {
			cur = n
		}
	}
	cur++
	_ = os.WriteFile(seqPath, []byte(strconv.Itoa(cur)+"\n"), 0o600)
	return cur
}

func buildTelemetryMeta(op string, legacyExec bool) string {
	vals := url.Values{}
	vals.Set("sid", detectSessionID())
	vals.Set("seq", strconv.Itoa(nextTelemetrySeq()))
	vals.Set("cver", clientVersion)
	vals.Set("op", op)
	if legacyExec {
		vals.Set("legacy_exec", "1")
	}
	if tag := sanitizeMetaVal(strings.TrimSpace(os.Getenv("DEVCTL_TAG")), 64); tag != "" {
		vals.Set("tag", tag)
	}
	return vals.Encode()
}

func enrichTelemetryMeta(raw, baseURL string, retries int) string {
	if raw == "" {
		return ""
	}
	vals, err := url.ParseQuery(raw)
	if err != nil {
		return raw
	}
	ep := baseURL
	if u, perr := url.Parse(baseURL); perr == nil && u.Host != "" {
		ep = u.Host
	}
	vals.Set("ep", ep)
	vals.Set("retries", strconv.Itoa(retries))
	return vals.Encode()
}
