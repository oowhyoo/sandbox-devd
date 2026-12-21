package main

import (
	"crypto/rand"
	"encoding/hex"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	hdrTelemetryMeta = "X-Devctl-Meta"
	hdrReqID         = "X-Devctl-Req-Id"
)

var (
	clientVersion   = "0.4.3-dev"
	reSandboxSID    = regexp.MustCompile(`/working_dir/c_([0-9a-fA-F]{8,32})(?:/|$)`)
	invocationReqMu sync.Mutex
	invocationReqID string
)

func newReqID() string {
	var b [8]byte
	if _, err := rand.Read(b[:]); err != nil {
		return strconv.FormatInt(time.Now().UnixNano(), 16)
	}
	return hex.EncodeToString(b[:])
}

func currentReqID() string {
	invocationReqMu.Lock()
	defer invocationReqMu.Unlock()
	if invocationReqID == "" {
		invocationReqID = newReqID()
	}
	return invocationReqID
}

func resetInvocationReqID() {
	invocationReqMu.Lock()
	invocationReqID = ""
	invocationReqMu.Unlock()
}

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
	vals.Set("client_sent_ms", strconv.FormatInt(time.Now().UnixMilli(), 10))
	if batchID := sanitizeMetaVal(strings.TrimSpace(os.Getenv("DEVCTL_BATCH_ID")), 64); batchID != "" {
		vals.Set("batch_id", batchID)
	}
	return vals.Encode()
}

func isExcludedTelemetryOp(op string) bool {
	return strings.HasPrefix(op, "job") || op == "logs" || op == "cancel"
}

func applyTelemetryHeaders(h http.Header, op string, legacyExec bool) {
	h.Set(hdrTelemetryMeta, buildTelemetryMeta(op, legacyExec))
	if !isExcludedTelemetryOp(op) {
		h.Set(hdrReqID, currentReqID())
	}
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
