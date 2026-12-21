package patch

import (
	"errors"
	"fmt"
	"os"
	"sort"
	"strconv"
	"strings"

	"devd/internal/pathguard"
)

const mismatchContextRadius = 10

// EditBlock describes one target/replacement operation on a single file.
type EditBlock struct {
	Target      string `json:"target"`
	Replacement string `json:"replacement"`
	AllowAll    bool   `json:"allow_all,omitempty"`
}

// EditOptions specifies parameters for a single-file atomic EditFile operation.
type EditOptions struct {
	CWD    string      `json:"cwd,omitempty"`
	Path   string      `json:"path"`
	Edits  []EditBlock `json:"edits"`
	DryRun bool        `json:"dry_run,omitempty"`
}

// EditResult is the structured JSON response returned by EditFile.
type EditResult struct {
	Path      string `json:"path"`
	Applied   int    `json:"applied"`
	Diff      string `json:"diff"`
	MatchTier int    `json:"match_tier,omitempty"`
}

// EditMismatchError carries nearest ±10-line diagnostic context for HTTP 422.
type EditMismatchError struct {
	Msg              string
	NearestStartLine int
	NearestSnippet   string
}

func (e *EditMismatchError) Error() string { return e.Msg }

// EditFile applies one or more target/replacement blocks atomically to a single
// file guarded by guard and serialized on canonical path via locker.
func EditFile(guard *pathguard.Guard, locker *PerPathLocker, opts EditOptions) (*EditResult, error) {
	if err := validateEditOptions(opts); err != nil {
		return nil, err
	}
	baseCWD, err := resolveBaseCWD(guard, opts.CWD)
	if err != nil {
		return nil, err
	}
	canon, err := resolveWritePath(guard, baseCWD, opts.Path)
	if err != nil {
		return nil, err
	}
	if locker != nil {
		unlock := locker.Lock(canon)
		defer unlock()
	}
	raw, perm, err := readEditableFile(canon, opts.Path)
	if err != nil {
		return nil, err
	}
	sf := parseSourceFile(string(raw))
	origLines := sf.lineTexts()
	reps, matchTier, err := planEditReplacements(origLines, opts.Path, opts.Edits)
	if err != nil {
		return nil, err
	}
	diff := formatUnifiedDiff(origLines, reps, 1)
	if !opts.DryRun {
		sf.applyReplacements(reps)
		if err := atomicWriteFile(canon, []byte(sf.intoContents()), perm); err != nil {
			var ae *ApplyError
			if errors.As(err, &ae) {
				return nil, err
			}
			return nil, &ApplyError{Kind: ErrKindIO, Err: err}
		}
	}
	return &EditResult{Path: opts.Path, Applied: len(reps), Diff: diff, MatchTier: matchTier}, nil
}

func validateEditOptions(opts EditOptions) error {
	if strings.TrimSpace(opts.Path) == "" {
		return &ApplyError{Kind: ErrKindParse, Err: errors.New("path is required")}
	}
	if len(opts.Edits) == 0 {
		return &ApplyError{Kind: ErrKindParse, Err: errors.New("edits must not be empty")}
	}
	for i, blk := range opts.Edits {
		if blk.Target == "" {
			return &ApplyError{
				Kind: ErrKindParse,
				Err:  fmt.Errorf("edit_file: block %d target must not be empty", i+1),
			}
		}
	}
	return nil
}

func readEditableFile(canon, displayPath string) ([]byte, os.FileMode, error) {
	info, err := os.Stat(canon)
	if errors.Is(err, os.ErrNotExist) {
		return nil, 0, &ApplyError{Kind: ErrKindNotFound, Err: fmt.Errorf("file not found: %s", displayPath)}
	}
	if err != nil {
		return nil, 0, &ApplyError{Kind: ErrKindIO, Err: err}
	}
	if info.IsDir() {
		return nil, 0, &ApplyError{Kind: ErrKindParse, Err: fmt.Errorf("path is a directory: %s", displayPath)}
	}
	raw, err := os.ReadFile(canon)
	if err != nil {
		return nil, 0, &ApplyError{Kind: ErrKindIO, Err: err}
	}
	if isBinarySample(raw) {
		return nil, 0, &ApplyError{Kind: ErrKindMatch, Err: fmt.Errorf("%w: %s", ErrBinaryFile, displayPath)}
	}
	return raw, info.Mode().Perm(), nil
}

func planEditReplacements(origLines []string, displayPath string, edits []EditBlock) ([]replacement, int, error) {
	var reps []replacement
	maxTier := 0
	for i, blk := range edits {
		blockReps, tier, err := matchEditBlock(origLines, displayPath, i+1, blk)
		if err != nil {
			return nil, 0, err
		}
		if tier > maxTier {
			maxTier = tier
		}
		reps = append(reps, blockReps...)
	}
	sort.Slice(reps, func(i, j int) bool {
		return reps[i].startIdx < reps[j].startIdx
	})
	for i := 1; i < len(reps); i++ {
		if reps[i].startIdx < reps[i-1].startIdx+reps[i-1].oldLen {
			return nil, 0, &ApplyError{
				Kind: ErrKindConflict,
				Err:  fmt.Errorf("edit_file: overlapping edit blocks in %s", displayPath),
			}
		}
	}
	return reps, maxTier, nil
}

func matchEditBlock(origLines []string, displayPath string, blockNum int, blk EditBlock) ([]replacement, int, error) {
	patLines := splitEditLines(blk.Target)
	repLines := splitEditLines(blk.Replacement)
	matches, tier, ok := seekAllSequenceTier(origLines, patLines, 0)
	if !ok {
		startLine, snippet := findNearestWindow(origLines, patLines, mismatchContextRadius)
		return nil, 0, &ApplyError{
			Kind: ErrKindMatch,
			Err: &EditMismatchError{
				Msg:              fmt.Sprintf("edit_file: block %d target not found in %s", blockNum, displayPath),
				NearestStartLine: startLine,
				NearestSnippet:   snippet,
			},
		}
	}
	if len(matches) > 1 && !blk.AllowAll {
		return nil, 0, &ApplyError{
			Kind: ErrKindConflict,
			Err: fmt.Errorf(
				"edit_file: block %d target matched %d locations in %s (lines %s); expand context or pass --all",
				blockNum, len(matches), displayPath, formatLineList(matches),
			),
		}
	}
	return buildNonOverlappingReps(matches, len(patLines), repLines), tier, nil
}

func buildNonOverlappingReps(matches []int, oldLen int, repLines []string) []replacement {
	out := make([]replacement, 0, len(matches))
	prevEnd := -1
	for _, m := range matches {
		if m < prevEnd {
			continue
		}
		out = append(out, replacement{startIdx: m, oldLen: oldLen, newLines: repLines})
		prevEnd = m + oldLen
	}
	return out
}

func splitEditLines(s string) []string {
	if s == "" {
		return nil
	}
	norm := strings.ReplaceAll(s, "\r\n", "\n")
	norm = strings.ReplaceAll(norm, "\r", "\n")
	norm = strings.TrimSuffix(norm, "\n")
	return strings.Split(norm, "\n")
}

func formatLineList(zeroBased []int) string {
	parts := make([]string, len(zeroBased))
	for i, idx := range zeroBased {
		parts[i] = strconv.Itoa(idx + 1)
	}
	return strings.Join(parts, ", ")
}

func findNearestWindow(lines, pattern []string, radius int) (int, string) {
	if len(lines) == 0 {
		return 0, ""
	}
	winLen := minInt(maxInt(len(pattern), 1), len(lines))
	bestStart := 0
	bestScore := -1
	for i := 0; i <= len(lines)-winLen; i++ {
		if score := scoreWindow(lines[i:i+winLen], pattern); score > bestScore {
			bestScore = score
			bestStart = i
		}
	}
	winStart := maxInt(0, bestStart-radius)
	winEnd := minInt(len(lines), bestStart+winLen+radius)
	var b strings.Builder
	for i := winStart; i < winEnd; i++ {
		fmt.Fprintf(&b, "%d: %s\n", i+1, lines[i])
	}
	return winStart + 1, strings.TrimSuffix(b.String(), "\n")
}

func scoreWindow(window, pattern []string) int {
	score := 0
	n := minInt(len(window), len(pattern))
	for i := 0; i < n; i++ {
		score += scoreLineSimilarity(window[i], pattern[i])
	}
	return score
}

func scoreLineSimilarity(line, pat string) int {
	nl := normalisePunct(line)
	np := normalisePunct(pat)
	if nl == "" || np == "" {
		return 0
	}
	if nl == np {
		return 100
	}
	score := 0
	if strings.Contains(nl, np) || strings.Contains(np, nl) {
		score += 40
	}
	patTokens := strings.Fields(np)
	for _, tok := range patTokens {
		if strings.Contains(nl, tok) {
			score += 5
		}
	}
	return score
}
