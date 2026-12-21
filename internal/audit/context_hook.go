package audit

import (
	"context"
	"path/filepath"
	"strings"
	"sync"
)

const (
	FileErrNone      = "none"
	FileErrParse     = "parse"
	FileErrConflict  = "conflict"
	FileErrMatch     = "match"
	FileErrForbidden = "forbidden"
	FileErrIO        = "io"
	FileErrInvalid   = "invalid"

	ContinueNone       = "none"
	ContinueNextLine   = "next_line"
	ContinueNextOffset = "next_offset"

	TermExit     = "exit"
	TermTimeout  = "timeout"
	TermCanceled = "canceled"
	TermSignal   = "signal"
)

var (
	validFileErrs = map[string]bool{
		FileErrNone: true, FileErrParse: true, FileErrConflict: true,
		FileErrMatch: true, FileErrForbidden: true, FileErrIO: true, FileErrInvalid: true,
	}
	validContinueModes = map[string]bool{
		ContinueNone: true, ContinueNextLine: true, ContinueNextOffset: true,
	}
	validTermReasons = map[string]bool{
		TermExit: true, TermTimeout: true, TermCanceled: true, TermSignal: true,
	}
)

// CallMeta carries optional structured primitive quality metadata from request
// handlers to Recorder.Middleware without coupling sibling packages.
type CallMeta struct {
	MatchTier      int
	FileErr        string
	ReadLines      int
	ReadBytes      int64
	SliceTruncated bool
	ContinueMode   string
	SpillReadback  bool
	SpillID        string
	TermReason     string
	ExitSig        int
}

type callMetaBox struct {
	mu   sync.Mutex
	meta CallMeta
}

type callMetaCtxKey struct{}

func withCallMetaBox(ctx context.Context, box *callMetaBox) context.Context {
	return context.WithValue(ctx, callMetaCtxKey{}, box)
}

// UpdateCallMeta mutates the per-request CallMeta attached by Recorder.Middleware.
// It is a safe no-op when called outside audit middleware.
func UpdateCallMeta(ctx context.Context, fn func(*CallMeta)) {
	if ctx == nil || fn == nil {
		return
	}
	box, ok := ctx.Value(callMetaCtxKey{}).(*callMetaBox)
	if !ok || box == nil {
		return
	}
	box.mu.Lock()
	fn(&box.meta)
	box.mu.Unlock()
}

func (b *callMetaBox) applyTo(ev *Event) {
	if b == nil || ev == nil {
		return
	}
	b.mu.Lock()
	m := b.meta
	b.mu.Unlock()
	applyCallMeta(ev, m)
}

func applyCallMeta(ev *Event, m CallMeta) {
	if m.MatchTier >= 1 && m.MatchTier <= 4 {
		ev.MatchTier = m.MatchTier
	}
	if validFileErrs[m.FileErr] {
		ev.FileErr = m.FileErr
	}
	if m.ReadLines > 0 {
		ev.ReadLines = m.ReadLines
	}
	if m.ReadBytes > 0 {
		ev.ReadBytes = m.ReadBytes
	}
	if m.SliceTruncated {
		ev.SliceTruncated = true
	}
	if validContinueModes[m.ContinueMode] {
		ev.ContinueMode = m.ContinueMode
	}
	if m.SpillReadback {
		ev.SpillReadback = true
	}
	if id := sanitizeIDToken(m.SpillID, maxIDTokenLen); id != "" {
		ev.SpillID = id
	}
	if validTermReasons[m.TermReason] {
		ev.TermReason = m.TermReason
	}
	if m.ExitSig > 0 && ev.TermReason == TermSignal {
		ev.ExitSig = m.ExitSig
	}
}

// SpillIDFromPath derives a stable short spill identifier from a devd spill
// file path or basename matching stdout-*.log.
func SpillIDFromPath(path string) string {
	base := filepath.Base(strings.TrimSpace(path))
	if !strings.HasPrefix(base, "stdout-") || !strings.HasSuffix(base, ".log") {
		return ""
	}
	stem := strings.TrimSuffix(strings.TrimPrefix(base, "stdout-"), ".log")
	return sanitizeIDToken(stem, maxIDTokenLen)
}
