package patch

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strings"

	"devd/internal/pathguard"
)

// ApplyErrorKind classifies patch application failures for HTTP status mapping.
type ApplyErrorKind int

const (
	ErrKindParse ApplyErrorKind = iota
	ErrKindMatch
	ErrKindForbidden
	ErrKindNotFound
	ErrKindConflict
	ErrKindIO
)

// ApplyError carries a classified error from Apply.
type ApplyError struct {
	Kind ApplyErrorKind
	Err  error
}

func (e *ApplyError) Error() string { return e.Err.Error() }
func (e *ApplyError) Unwrap() error { return e.Err }

// FileResult describes one file change applied (or previewed) by Apply.
type FileResult struct {
	Op     string `json:"op"`
	Path   string `json:"path"`
	MoveTo string `json:"move_to,omitempty"`
	Diff   string `json:"diff,omitempty"`
}

// Result is the structured response returned by Apply.
type Result struct {
	DryRun bool         `json:"dry_run"`
	Files  []FileResult `json:"files"`
}

type virtualEntry struct {
	exists  bool
	content string
	mode    os.FileMode
	dirty   bool
	deleted bool
}

type virtualFS struct {
	guard   *pathguard.Guard
	baseCWD string
	overlay map[string]*virtualEntry
}

// Apply parses, validates, and atomically applies a Codex apply_patch envelope
// against the filesystem guarded by guard. If any hunk fails validation, zero
// files are modified on disk.
func Apply(guard *pathguard.Guard, cwd, patchText string, dryRun bool) (*Result, error) {
	hunks, err := Parse(patchText)
	if err != nil {
		return nil, &ApplyError{Kind: ErrKindParse, Err: err}
	}
	if len(hunks) == 0 {
		return nil, &ApplyError{Kind: ErrKindParse, Err: errors.New("No files were modified.")}
	}
	baseCWD, err := resolveBaseCWD(guard, cwd)
	if err != nil {
		return nil, err
	}

	vfs := &virtualFS{
		guard:   guard,
		baseCWD: baseCWD,
		overlay: make(map[string]*virtualEntry),
	}
	res := &Result{DryRun: dryRun}
	for _, h := range hunks {
		fr, err := vfs.applyHunk(h)
		if err != nil {
			return nil, err
		}
		res.Files = append(res.Files, fr)
	}
	if dryRun {
		return res, nil
	}
	if err := vfs.commit(); err != nil {
		return nil, err
	}
	return res, nil
}

func (v *virtualFS) applyHunk(h Hunk) (FileResult, error) {
	switch h.Kind {
	case HunkAdd:
		return v.applyAdd(h)
	case HunkDelete:
		return v.applyDelete(h)
	default:
		return v.applyUpdate(h)
	}
}

func (v *virtualFS) loadFile(canon string) (*virtualEntry, error) {
	if e, ok := v.overlay[canon]; ok {
		return e, nil
	}
	info, err := os.Stat(canon)
	if errors.Is(err, os.ErrNotExist) {
		e := &virtualEntry{exists: false, mode: 0o644}
		v.overlay[canon] = e
		return e, nil
	}
	if err != nil {
		return nil, &ApplyError{Kind: ErrKindIO, Err: err}
	}
	if info.IsDir() {
		return nil, &ApplyError{Kind: ErrKindMatch, Err: fmt.Errorf("path is a directory: %s", canon)}
	}
	raw, err := os.ReadFile(canon)
	if err != nil {
		return nil, &ApplyError{Kind: ErrKindIO, Err: err}
	}
	e := &virtualEntry{exists: true, content: string(raw), mode: info.Mode().Perm()}
	v.overlay[canon] = e
	return e, nil
}

func (v *virtualFS) applyAdd(h Hunk) (FileResult, error) {
	dst, err := resolveWritePath(v.guard, v.baseCWD, h.Path)
	if err != nil {
		return FileResult{}, err
	}
	entry, err := v.loadFile(dst)
	if err != nil {
		return FileResult{}, err
	}
	entry.exists = true
	entry.deleted = false
	entry.dirty = true
	entry.content = h.Contents
	if entry.mode == 0 {
		entry.mode = 0o644
	}
	return FileResult{Op: "A", Path: h.Path}, nil
}

func (v *virtualFS) applyDelete(h Hunk) (FileResult, error) {
	src, err := resolveWritePath(v.guard, v.baseCWD, h.Path)
	if err != nil {
		return FileResult{}, err
	}
	entry, err := v.loadFile(src)
	if err != nil {
		return FileResult{}, err
	}
	if !entry.exists {
		return FileResult{}, &ApplyError{Kind: ErrKindNotFound, Err: fmt.Errorf("Failed to delete missing file %s", h.Path)}
	}
	entry.exists = false
	entry.deleted = true
	entry.dirty = false
	entry.content = ""
	return FileResult{Op: "D", Path: h.Path}, nil
}

func (v *virtualFS) applyUpdate(h Hunk) (FileResult, error) {
	src, err := resolveWritePath(v.guard, v.baseCWD, h.Path)
	if err != nil {
		return FileResult{}, err
	}
	entry, err := v.loadFile(src)
	if err != nil {
		return FileResult{}, err
	}
	if !entry.exists {
		return FileResult{}, &ApplyError{Kind: ErrKindNotFound, Err: fmt.Errorf("Failed to read file to update %s", h.Path)}
	}

	sf := parseSourceFile(entry.content)
	origLines := sf.lineTexts()
	reps, err := computeReplacements(origLines, h.Path, h.Chunks)
	if err != nil {
		return FileResult{}, &ApplyError{Kind: ErrKindMatch, Err: err}
	}
	sf.applyReplacements(reps)
	newContent := sf.intoContents()
	diffStr := formatUnifiedDiff(origLines, reps, 1)

	if h.MovePath != "" {
		return v.applyMove(src, entry, h, newContent, diffStr)
	}
	entry.content = newContent
	entry.dirty = true
	entry.deleted = false
	return FileResult{Op: "M", Path: h.Path, Diff: diffStr}, nil
}

func (v *virtualFS) applyMove(src string, srcEntry *virtualEntry, h Hunk, newContent, diffStr string) (FileResult, error) {
	dst, err := resolveWritePath(v.guard, v.baseCWD, h.MovePath)
	if err != nil {
		return FileResult{}, err
	}
	dstEntry, err := v.loadFile(dst)
	if err != nil {
		return FileResult{}, err
	}
	dstEntry.exists = true
	dstEntry.deleted = false
	dstEntry.dirty = true
	dstEntry.content = newContent
	dstEntry.mode = srcEntry.mode
	if dst != src {
		srcEntry.exists = false
		srcEntry.deleted = true
		srcEntry.dirty = false
		srcEntry.content = ""
	}
	return FileResult{Op: "R", Path: h.Path, MoveTo: h.MovePath, Diff: diffStr}, nil
}

func (v *virtualFS) commit() error {
	paths := make([]string, 0, len(v.overlay))
	for p := range v.overlay {
		paths = append(paths, p)
	}
	sort.Strings(paths)
	if err := v.commitWrites(paths); err != nil {
		return err
	}
	return v.commitDeletes(paths)
}

func (v *virtualFS) commitWrites(paths []string) error {
	for _, p := range paths {
		e := v.overlay[p]
		if !e.dirty || !e.exists {
			continue
		}
		if err := atomicWriteFile(p, []byte(e.content), e.mode); err != nil {
			return &ApplyError{Kind: ErrKindIO, Err: err}
		}
	}
	return nil
}

func (v *virtualFS) commitDeletes(paths []string) error {
	for _, p := range paths {
		e := v.overlay[p]
		if !e.deleted || e.exists {
			continue
		}
		if err := os.Remove(p); err != nil && !errors.Is(err, os.ErrNotExist) {
			return &ApplyError{Kind: ErrKindIO, Err: err}
		}
	}
	return nil
}

func computeReplacements(origLines []string, path string, chunks []UpdateFileChunk) ([]replacement, error) {
	var reps []replacement
	lineIdx := 0
	for _, chunk := range chunks {
		chunkReps, nextIdx, err := resolveChunkReplacements(origLines, path, lineIdx, chunk)
		if err != nil {
			return nil, err
		}
		reps = append(reps, chunkReps...)
		lineIdx = nextIdx
	}
	sort.Slice(reps, func(i, j int) bool { return reps[i].startIdx < reps[j].startIdx })
	return reps, nil
}

func resolveChunkReplacements(origLines []string, path string, lineIdx int, chunk UpdateFileChunk) ([]replacement, int, error) {
	if chunk.HasChangeContext {
		idx, ok := seekSequence(origLines, []string{chunk.ChangeContext}, lineIdx, false)
		if !ok {
			return nil, 0, fmt.Errorf("Failed to find context '%s' in %s", chunk.ChangeContext, path)
		}
		lineIdx = idx + 1
	}
	if len(chunk.OldLines) == 0 {
		rep := replacement{startIdx: len(origLines), newLines: append([]string(nil), chunk.NewLines...)}
		return []replacement{rep}, lineIdx, nil
	}
	pattern, newSlice, startIdx, ok := locateChunkLines(origLines, lineIdx, chunk)
	if !ok {
		return nil, 0, fmt.Errorf("Failed to find expected lines in %s:\n%s", path, strings.Join(chunk.OldLines, "\n"))
	}
	reps := splitChunkByContext(startIdx, pattern, newSlice, chunk.ContextLineIndices)
	return reps, startIdx + len(pattern), nil
}

func locateChunkLines(origLines []string, lineIdx int, chunk UpdateFileChunk) ([]string, []string, int, bool) {
	pattern, newSlice := chunk.OldLines, chunk.NewLines
	if idx, ok := seekSequence(origLines, pattern, lineIdx, chunk.IsEndOfFile); ok {
		return pattern, newSlice, idx, true
	}
	if len(pattern) > 0 && pattern[len(pattern)-1] == "" {
		pattern = pattern[:len(pattern)-1]
		if len(newSlice) > 0 && newSlice[len(newSlice)-1] == "" {
			newSlice = newSlice[:len(newSlice)-1]
		}
		if idx, ok := seekSequence(origLines, pattern, lineIdx, chunk.IsEndOfFile); ok {
			return pattern, newSlice, idx, true
		}
	}
	return nil, nil, 0, false
}

func splitChunkByContext(startIdx int, pattern, newSlice []string, ctxPairs []ContextPair) []replacement {
	var reps []replacement
	oldStart, newStart := 0, 0
	for _, pair := range ctxPairs {
		if pair.OldIdx >= len(pattern) || pair.NewIdx >= len(newSlice) {
			break
		}
		if oldStart != pair.OldIdx || newStart != pair.NewIdx {
			reps = append(reps, replacement{
				startIdx: startIdx + oldStart,
				oldLen:   pair.OldIdx - oldStart,
				newLines: append([]string(nil), newSlice[newStart:pair.NewIdx]...),
			})
		}
		oldStart = pair.OldIdx + 1
		newStart = pair.NewIdx + 1
	}
	if oldStart != len(pattern) || newStart != len(newSlice) {
		reps = append(reps, replacement{
			startIdx: startIdx + oldStart,
			oldLen:   len(pattern) - oldStart,
			newLines: append([]string(nil), newSlice[newStart:]...),
		})
	}
	return reps
}

func resolveBaseCWD(guard *pathguard.Guard, cwd string) (string, error) {
	if strings.TrimSpace(cwd) == "" {
		return guard.HomeDir(), nil
	}
	canon, err := guard.ResolveRead(cwd)
	if err != nil {
		return "", &ApplyError{Kind: ErrKindForbidden, Err: err}
	}
	return canon, nil
}

func resolveWritePath(guard *pathguard.Guard, baseCWD, rawPath string) (string, error) {
	canon, err := guard.ResolveWrite(joinTargetPath(baseCWD, rawPath))
	if err != nil {
		return "", &ApplyError{Kind: ErrKindForbidden, Err: err}
	}
	return canon, nil
}

func resolveReadPath(guard *pathguard.Guard, baseCWD, rawPath string) (string, error) {
	canon, err := guard.ResolveRead(joinTargetPath(baseCWD, rawPath))
	if err != nil {
		return "", &ApplyError{Kind: ErrKindForbidden, Err: err}
	}
	return canon, nil
}

func joinTargetPath(baseCWD, rawPath string) string {
	trimmed := strings.TrimSpace(rawPath)
	if trimmed == "~" || strings.HasPrefix(trimmed, "~/") || strings.HasPrefix(trimmed, `~\`) || filepath.IsAbs(trimmed) {
		return trimmed
	}
	return filepath.Join(baseCWD, filepath.FromSlash(trimmed))
}

func atomicWriteFile(target string, data []byte, mode os.FileMode) error {
	if mode == 0 {
		mode = 0o644
	}
	if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(filepath.Dir(target), ".devd-patch-*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	ok := false
	defer func() {
		_ = tmp.Close()
		if !ok {
			_ = os.Remove(tmpName)
		}
	}()
	if _, err := tmp.Write(data); err != nil {
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	_ = os.Chmod(tmpName, mode)
	if err := renameAtomic(tmpName, target); err != nil {
		return err
	}
	ok = true
	return nil
}

func renameAtomic(src, dst string) error {
	err := os.Rename(src, dst)
	if err != nil && runtime.GOOS == "windows" {
		_ = os.Remove(dst)
		return os.Rename(src, dst)
	}
	return err
}
