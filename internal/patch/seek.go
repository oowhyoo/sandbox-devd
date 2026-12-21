package patch

import (
	"strings"
	"unicode"
)

var seekMatchers = []func(a, b string) bool{
	eqExact,
	eqTrimEnd,
	eqTrimBoth,
	eqNormalized,
}

// seekSequence locates pattern within lines at or after start using Codex's
// 4-pass deterministic matching order: exact, rstrip, trim, Unicode punctuation.
func seekSequence(lines, pattern []string, start int, eof bool) (int, bool) {
	if len(pattern) == 0 {
		return start, true
	}
	if len(pattern) > len(lines) {
		return 0, false
	}
	searchStart := start
	if eof {
		if eofStart := len(lines) - len(pattern); eofStart > searchStart {
			searchStart = eofStart
		}
	}
	limit := len(lines) - len(pattern)
	if searchStart > limit {
		return 0, false
	}
	for _, eq := range seekMatchers {
		if idx, ok := findWithMatcher(lines, pattern, searchStart, limit, eq); ok {
			return idx, true
		}
	}
	return 0, false
}

// seekAllSequence returns all matching start indices for pattern within lines
// at or after start at the first matching tier in seekMatchers.
func seekAllSequence(lines, pattern []string, start int) ([]int, bool) {
	matches, _, ok := seekAllSequenceTier(lines, pattern, start)
	return matches, ok
}

// seekAllSequenceTier returns matching start indices and the 1-based match tier
// (1=exact, 2=trim end, 3=trim both, 4=Unicode punctuation).
func seekAllSequenceTier(lines, pattern []string, start int) ([]int, int, bool) {
	if len(pattern) == 0 || len(pattern) > len(lines) {
		return nil, 0, false
	}
	limit := len(lines) - len(pattern)
	if start > limit {
		return nil, 0, false
	}
	for i, eq := range seekMatchers {
		if matches := findAllWithMatcher(lines, pattern, start, limit, eq); len(matches) > 0 {
			return matches, i + 1, true
		}
	}
	return nil, 0, false
}

func findWithMatcher(lines, pattern []string, start, limit int, eq func(a, b string) bool) (int, bool) {
	for i := start; i <= limit; i++ {
		if matchSlice(lines[i:i+len(pattern)], pattern, eq) {
			return i, true
		}
	}
	return 0, false
}

func findAllWithMatcher(lines, pattern []string, start, limit int, eq func(a, b string) bool) []int {
	var out []int
	for i := start; i <= limit; i++ {
		if matchSlice(lines[i:i+len(pattern)], pattern, eq) {
			out = append(out, i)
		}
	}
	return out
}

func matchSlice(window, pattern []string, eq func(a, b string) bool) bool {
	for i, pat := range pattern {
		if !eq(window[i], pat) {
			return false
		}
	}
	return true
}

func eqExact(a, b string) bool { return a == b }

func eqTrimEnd(a, b string) bool {
	return strings.TrimRightFunc(a, unicode.IsSpace) == strings.TrimRightFunc(b, unicode.IsSpace)
}

func eqTrimBoth(a, b string) bool {
	return strings.TrimSpace(a) == strings.TrimSpace(b)
}

func eqNormalized(a, b string) bool {
	return normalisePunct(a) == normalisePunct(b)
}

func normalisePunct(s string) string {
	trimmed := strings.TrimSpace(s)
	var b strings.Builder
	b.Grow(len(trimmed))
	for _, r := range trimmed {
		b.WriteRune(mapUnicodePunct(r))
	}
	return b.String()
}

func mapUnicodePunct(r rune) rune {
	switch r {
	case '\u2010', '\u2011', '\u2012', '\u2013', '\u2014', '\u2015', '\u2212':
		return '-'
	case '\u2018', '\u2019', '\u201A', '\u201B':
		return '\''
	case '\u201C', '\u201D', '\u201E', '\u201F':
		return '"'
	case '\u00A0', '\u2002', '\u2003', '\u2004', '\u2005', '\u2006',
		'\u2007', '\u2008', '\u2009', '\u200A', '\u202F', '\u205F', '\u3000':
		return ' '
	default:
		return r
	}
}
