// Package patch implements a pure-Go port of OpenAI Codex's apply_patch
// (Apache-2.0, github.com/openai/codex/codex-rs/apply-patch) with multi-file
// virtual preflight atomicity, UTF-8 BOM preservation, and pathguard enforcement.
package patch

import (
	"fmt"
	"strings"
)

const (
	beginPatchMarker = "*** Begin Patch"
	endPatchMarker   = "*** End Patch"
	addFileMarker    = "*** Add File: "
	deleteFileMarker = "*** Delete File: "
	updateFileMarker = "*** Update File: "
	moveToMarker     = "*** Move to: "
	eofMarker        = "*** End of File"
	changeCtxMarker  = "@@ "
	emptyCtxMarker   = "@@"
	envIDMarker      = "*** Environment ID:"
)

// HunkKind identifies the file operation represented by a Hunk.
type HunkKind int

const (
	HunkAdd HunkKind = iota
	HunkDelete
	HunkUpdate
)

// Hunk represents one file-level add, delete, or update section in a patch.
type Hunk struct {
	Kind     HunkKind
	Path     string
	MovePath string
	Contents string
	Chunks   []UpdateFileChunk
}

// ContextPair maps an unchanged context line's index in OldLines and NewLines.
type ContextPair struct {
	OldIdx int
	NewIdx int
}

// UpdateFileChunk represents one @@ block inside an UpdateFile hunk.
type UpdateFileChunk struct {
	ChangeContext      string
	HasChangeContext   bool
	OldLines           []string
	NewLines           []string
	ContextLineIndices []ContextPair
	IsEndOfFile        bool
}

func (c *UpdateFileChunk) isEmpty() bool {
	return len(c.OldLines) == 0 && len(c.NewLines) == 0
}

func (c *UpdateFileChunk) pushContextLine(line string) {
	c.ContextLineIndices = append(c.ContextLineIndices, ContextPair{
		OldIdx: len(c.OldLines),
		NewIdx: len(c.NewLines),
	})
	c.OldLines = append(c.OldLines, line)
	c.NewLines = append(c.NewLines, line)
}

// ParseError reports a malformed patch envelope or hunk.
type ParseError struct {
	LineNumber int
	Message    string
}

func (e *ParseError) Error() string {
	if e.LineNumber > 0 {
		return fmt.Sprintf("invalid hunk at line %d, %s", e.LineNumber, e.Message)
	}
	return fmt.Sprintf("invalid patch: %s", e.Message)
}

type parseMode int

const (
	modeNotStarted parseMode = iota
	modeStartedPatch
	modeAddFile
	modeDeleteFile
	modeUpdateFile
	modeEndedPatch
)

// Parse parses a Codex apply_patch envelope (with lenient <<EOF unwrapping).
func Parse(raw string) ([]Hunk, error) {
	lines, err := checkPatchBoundariesLenient(splitPatchLines(strings.TrimSpace(raw)))
	if err != nil {
		return nil, err
	}
	p := &patchParser{mode: modeNotStarted}
	for _, line := range lines {
		p.lineNumber++
		if err := p.processLine(line); err != nil {
			return nil, err
		}
	}
	if p.mode != modeEndedPatch {
		return nil, &ParseError{Message: "The last line of the patch must be '*** End Patch'"}
	}
	return p.hunks, nil
}

func splitPatchLines(s string) []string {
	if s == "" {
		return nil
	}
	rawLines := strings.Split(s, "\n")
	for i, l := range rawLines {
		rawLines[i] = strings.TrimSuffix(l, "\r")
	}
	return rawLines
}

func checkPatchBoundariesStrict(lines []string) ([]string, error) {
	if len(lines) == 0 || strings.TrimSpace(lines[0]) != beginPatchMarker {
		return nil, &ParseError{Message: "The first line of the patch must be '*** Begin Patch'"}
	}
	if strings.TrimSpace(lines[len(lines)-1]) != endPatchMarker {
		return nil, &ParseError{Message: "The last line of the patch must be '*** End Patch'"}
	}
	return lines, nil
}

func checkPatchBoundariesLenient(lines []string) ([]string, error) {
	checked, err := checkPatchBoundariesStrict(lines)
	if err == nil || len(lines) < 4 {
		return checked, err
	}
	first := strings.TrimSpace(lines[0])
	last := strings.TrimSpace(lines[len(lines)-1])
	isHeredoc := (first == "<<EOF" || first == "<<'EOF'" || first == `<<"EOF"`) && strings.HasSuffix(last, "EOF")
	if !isHeredoc {
		return nil, err
	}
	inner, innerErr := checkPatchBoundariesStrict(lines[1 : len(lines)-1])
	if innerErr != nil {
		return nil, err
	}
	return inner, nil
}

type patchParser struct {
	mode           parseMode
	hunkLineNumber int
	lineNumber     int
	hasEnvID       bool
	hunks          []Hunk
}

func (p *patchParser) invalidHeaderErr(trimmed string) error {
	return &ParseError{
		LineNumber: p.lineNumber,
		Message:    fmt.Sprintf("'%s' is not a valid hunk header. Valid hunk headers: '*** Add File: {path}', '*** Delete File: {path}', '*** Update File: {path}'", trimmed),
	}
}

func (p *patchParser) unexpectedUpdateLineErr(line string) error {
	return &ParseError{
		LineNumber: p.lineNumber,
		Message:    fmt.Sprintf("Unexpected line found in update hunk: '%s'. Every line should start with ' ' (context line), '+' (added line), or '-' (removed line)", line),
	}
}

func (p *patchParser) ensureUpdateNotEmpty(line string) error {
	if len(p.hunks) == 0 {
		return nil
	}
	last := &p.hunks[len(p.hunks)-1]
	if last.Kind != HunkUpdate {
		return nil
	}
	if len(last.Chunks) == 0 && p.mode == modeUpdateFile {
		if last.MovePath != "" {
			return nil
		}
		return &ParseError{
			LineNumber: p.hunkLineNumber,
			Message:    fmt.Sprintf("Update file hunk for path '%s' is empty", last.Path),
		}
	}
	if len(last.Chunks) > 0 && last.Chunks[len(last.Chunks)-1].isEmpty() {
		if line == endPatchMarker {
			return &ParseError{LineNumber: p.lineNumber, Message: "Update hunk does not contain any lines"}
		}
		return p.unexpectedUpdateLineErr(line)
	}
	return nil
}

func (p *patchParser) handleHeaderOrEnd(trimmed string) (bool, error) {
	if p.mode == modeStartedPatch && strings.HasPrefix(trimmed, envIDMarker) {
		return true, p.parseEnvID(trimmed)
	}
	if trimmed == endPatchMarker {
		if err := p.ensureUpdateNotEmpty(trimmed); err != nil {
			return false, err
		}
		p.mode = modeEndedPatch
		return true, nil
	}
	hunk, mode, ok := matchFileHeader(trimmed)
	if !ok {
		return false, nil
	}
	if err := p.ensureUpdateNotEmpty(trimmed); err != nil {
		return false, err
	}
	p.hunks = append(p.hunks, hunk)
	p.mode = mode
	if mode == modeUpdateFile {
		p.hunkLineNumber = p.lineNumber
	}
	return true, nil
}

func (p *patchParser) parseEnvID(trimmed string) error {
	if p.hasEnvID {
		return &ParseError{Message: "apply_patch environment_id cannot be specified more than once"}
	}
	if strings.TrimSpace(strings.TrimPrefix(trimmed, envIDMarker)) == "" {
		return &ParseError{Message: "apply_patch environment_id cannot be empty"}
	}
	p.hasEnvID = true
	return nil
}

func matchFileHeader(trimmed string) (Hunk, parseMode, bool) {
	if path, ok := strings.CutPrefix(trimmed, addFileMarker); ok {
		return Hunk{Kind: HunkAdd, Path: path}, modeAddFile, true
	}
	if path, ok := strings.CutPrefix(trimmed, deleteFileMarker); ok {
		return Hunk{Kind: HunkDelete, Path: path}, modeDeleteFile, true
	}
	if path, ok := strings.CutPrefix(trimmed, updateFileMarker); ok {
		return Hunk{Kind: HunkUpdate, Path: path}, modeUpdateFile, true
	}
	return Hunk{}, modeNotStarted, false
}

func (p *patchParser) processLine(line string) error {
	trimmed := strings.TrimSpace(line)
	switch p.mode {
	case modeNotStarted:
		if trimmed != beginPatchMarker {
			return &ParseError{Message: "The first line of the patch must be '*** Begin Patch'"}
		}
		p.mode = modeStartedPatch
		return nil
	case modeStartedPatch, modeDeleteFile:
		return p.processHeaderOnlyLine(trimmed)
	case modeAddFile:
		return p.processAddLine(line, trimmed)
	case modeUpdateFile:
		return p.processUpdateLine(line)
	case modeEndedPatch:
		if trimmed == "" {
			return nil
		}
		return &ParseError{LineNumber: p.lineNumber, Message: fmt.Sprintf("Unexpected content after '*** End Patch': '%s'", line)}
	}
	return nil
}

func (p *patchParser) processHeaderOnlyLine(trimmed string) error {
	handled, err := p.handleHeaderOrEnd(trimmed)
	if err != nil || handled {
		return err
	}
	return p.invalidHeaderErr(trimmed)
}

func (p *patchParser) processAddLine(line, trimmed string) error {
	handled, err := p.handleHeaderOrEnd(trimmed)
	if err != nil || handled {
		return err
	}
	if body, ok := strings.CutPrefix(line, "+"); ok && len(p.hunks) > 0 {
		p.hunks[len(p.hunks)-1].Contents += body + "\n"
		return nil
	}
	return p.invalidHeaderErr(trimmed)
}

func (p *patchParser) processUpdateLine(line string) error {
	updateLine := strings.TrimRight(line, " \t\r")
	if handled, err := p.handleHeaderOrEnd(updateLine); err != nil || handled {
		return err
	}
	h := &p.hunks[len(p.hunks)-1]
	if handled, err := p.handleUpdateControl(h, line, updateLine); err != nil || handled {
		return err
	}
	if appendUpdateBodyLine(h, line) {
		return nil
	}
	if len(h.Chunks) > 0 && !h.Chunks[len(h.Chunks)-1].isEmpty() {
		return &ParseError{
			LineNumber: p.lineNumber,
			Message:    fmt.Sprintf("Expected update hunk to start with a @@ context marker, got: '%s'", line),
		}
	}
	return p.unexpectedUpdateLineErr(line)
}

func (p *patchParser) handleUpdateControl(h *Hunk, line, updateLine string) (bool, error) {
	if len(h.Chunks) > 0 && h.Chunks[len(h.Chunks)-1].IsEndOfFile {
		return p.handleAfterEOF(line, updateLine)
	}
	if len(h.Chunks) == 0 && h.MovePath == "" {
		if moveTo, ok := strings.CutPrefix(updateLine, moveToMarker); ok {
			h.MovePath = moveTo
			return true, nil
		}
	}
	if updateLine == emptyCtxMarker || strings.HasPrefix(updateLine, changeCtxMarker) {
		return true, p.startUpdateChunk(h, line, updateLine)
	}
	if updateLine == eofMarker {
		return true, p.markChunkEOF(h)
	}
	return false, nil
}

func (p *patchParser) handleAfterEOF(line, updateLine string) (bool, error) {
	if updateLine == "" {
		return true, nil
	}
	if updateLine == emptyCtxMarker || strings.HasPrefix(updateLine, changeCtxMarker) {
		return false, nil
	}
	return false, &ParseError{
		LineNumber: p.lineNumber,
		Message:    fmt.Sprintf("Expected update hunk to start with a @@ context marker, got: '%s'", line),
	}
}

func (p *patchParser) startUpdateChunk(h *Hunk, line, updateLine string) error {
	if len(h.Chunks) > 0 && h.Chunks[len(h.Chunks)-1].isEmpty() {
		return p.unexpectedUpdateLineErr(line)
	}
	if updateLine == emptyCtxMarker {
		h.Chunks = append(h.Chunks, UpdateFileChunk{})
		return nil
	}
	ctx := strings.TrimPrefix(updateLine, changeCtxMarker)
	h.Chunks = append(h.Chunks, UpdateFileChunk{ChangeContext: ctx, HasChangeContext: true})
	return nil
}

func (p *patchParser) markChunkEOF(h *Hunk) error {
	if len(h.Chunks) == 0 || h.Chunks[len(h.Chunks)-1].isEmpty() {
		return &ParseError{LineNumber: p.lineNumber, Message: "Update hunk does not contain any lines"}
	}
	h.Chunks[len(h.Chunks)-1].IsEndOfFile = true
	return nil
}

func appendUpdateBodyLine(h *Hunk, line string) bool {
	if line == "" {
		ensureChunk(h).pushContextLine("")
		return true
	}
	if rest, ok := strings.CutPrefix(line, " "); ok {
		ensureChunk(h).pushContextLine(rest)
		return true
	}
	if rest, ok := strings.CutPrefix(line, "+"); ok {
		c := ensureChunk(h)
		c.NewLines = append(c.NewLines, rest)
		return true
	}
	if rest, ok := strings.CutPrefix(line, "-"); ok {
		c := ensureChunk(h)
		c.OldLines = append(c.OldLines, rest)
		return true
	}
	return false
}

func ensureChunk(h *Hunk) *UpdateFileChunk {
	if len(h.Chunks) == 0 {
		h.Chunks = append(h.Chunks, UpdateFileChunk{})
	}
	return &h.Chunks[len(h.Chunks)-1]
}
