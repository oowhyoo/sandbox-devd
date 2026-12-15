package audit

import (
	"strings"
	"unicode"
)

const redactedMarker = "[REDACTED]"

var sensitiveKeySegments = map[string]bool{
	"key":        true,
	"apikey":     true,
	"token":      true,
	"secret":     true,
	"password":   true,
	"passwd":     true,
	"pwd":        true,
	"auth":       true,
	"credential": true,
	"cred":       true,
	"cookie":     true,
	"private":    true,
}

type secretPrefixRule struct {
	prefix string
	minLen int
}

var knownSecretPrefixes = []secretPrefixRule{
	{prefix: "dvk1_", minLen: 8},
	{prefix: "dvt1.", minLen: 8},
	{prefix: "sk-", minLen: 16},
	{prefix: "ghp_", minLen: 16},
	{prefix: "gho_", minLen: 16},
	{prefix: "ghu_", minLen: 16},
	{prefix: "ghs_", minLen: 16},
	{prefix: "ghr_", minLen: 16},
	{prefix: "github_pat_", minLen: 20},
	{prefix: "AIza", minLen: 20},
	{prefix: "AKIA", minLen: 16},
	{prefix: "xoxb-", minLen: 16},
	{prefix: "xoxp-", minLen: 16},
	{prefix: "xoxa-", minLen: 16},
	{prefix: "xoxr-", minLen: 16},
	{prefix: "xoxs-", minLen: 16},
}

func isASCIISpace(b byte) bool {
	return b == ' ' || b == '\t' || b == '\n' || b == '\r' || b == '\v' || b == '\f'
}

// RedactText performs single-pass structural token redaction without fragile regexes.
func RedactText(s string) string {
	if s == "" {
		return ""
	}
	var out strings.Builder
	out.Grow(len(s))
	redactNext := false
	i := 0
	for i < len(s) {
		if isASCIISpace(s[i]) {
			out.WriteByte(s[i])
			i++
			continue
		}
		j := i
		for j < len(s) && !isASCIISpace(s[j]) {
			j++
		}
		replaced, nextSecret := redactToken(s[i:j], redactNext)
		out.WriteString(replaced)
		redactNext = nextSecret
		i = j
	}
	return out.String()
}

func redactToken(tok string, prevExpectsSecret bool) (string, bool) {
	inner := trimTokenEdges(tok)
	if prevExpectsSecret && !strings.HasPrefix(inner, "-") {
		return replaceInner(tok, redactedMarker), false
	}
	if strings.EqualFold(inner, "bearer") || isSensitiveFlag(inner) {
		return tok, true
	}
	if red, ok := redactKVToken(tok); ok {
		return red, false
	}
	if looksLikeSecretValue(inner) {
		return replaceInner(tok, redactedMarker), false
	}
	return tok, false
}

func trimTokenEdges(tok string) string {
	return strings.Trim(tok, `"'()[]{},;`)
}

func replaceInner(tok, replacement string) string {
	start := 0
	for start < len(tok) && strings.ContainsRune(`"'()[]{},;`, rune(tok[start])) {
		start++
	}
	end := len(tok)
	for end > start && strings.ContainsRune(`"'()[]{},;`, rune(tok[end-1])) {
		end--
	}
	return tok[:start] + replacement + tok[end:]
}

func isSensitiveFlag(inner string) bool {
	if !strings.HasPrefix(inner, "--") || strings.ContainsAny(inner, "=:") {
		return false
	}
	name := strings.TrimLeft(inner, "-")
	if strings.EqualFold(name, "private") {
		return false
	}
	return hasSensitiveKeySegment(name)
}

func redactKVToken(tok string) (string, bool) {
	sepIdx := findKVSeparator(tok)
	if sepIdx <= 0 || sepIdx+1 >= len(tok) {
		return "", false
	}
	keyPart := trimTokenEdges(tok[:sepIdx])
	valPart := trimTokenEdges(tok[sepIdx+1:])
	if valPart == "" {
		return "", false
	}
	if !hasSensitiveKeySegment(keyPart) && !looksLikeSecretValue(valPart) {
		return "", false
	}
	return tok[:sepIdx+1] + replaceInner(tok[sepIdx+1:], redactedMarker), true
}

func findKVSeparator(tok string) int {
	if eq := strings.IndexByte(tok, '='); eq > 0 {
		return eq
	}
	colon := strings.IndexByte(tok, ':')
	if colon <= 0 || strings.HasPrefix(tok[colon:], "://") {
		return -1
	}
	return colon
}

func hasSensitiveKeySegment(key string) bool {
	key = strings.TrimLeft(key, "-")
	if key == "" {
		return false
	}
	for _, seg := range splitKeySegments(key) {
		if sensitiveKeySegments[seg] {
			return true
		}
	}
	return false
}

func splitKeySegments(key string) []string {
	var segs []string
	var cur strings.Builder
	flush := func() {
		if cur.Len() > 0 {
			segs = append(segs, strings.ToLower(cur.String()))
			cur.Reset()
		}
	}
	var prev rune
	for _, r := range key {
		if r == '_' || r == '-' || r == '.' || r == '/' {
			flush()
			prev = 0
			continue
		}
		if unicode.IsUpper(r) && unicode.IsLower(prev) {
			flush()
		}
		cur.WriteRune(r)
		prev = r
	}
	flush()
	return segs
}

func looksLikeSecretValue(val string) bool {
	if val == "" {
		return false
	}
	for _, rule := range knownSecretPrefixes {
		if strings.HasPrefix(val, rule.prefix) && len(val) >= rule.minLen {
			return true
		}
	}
	return strings.HasPrefix(val, "eyJ") && len(val) >= 30 && strings.Count(val, ".") == 2
}
