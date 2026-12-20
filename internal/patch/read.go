package patch

import (
	"bytes"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"

	"devd/internal/pathguard"
)

const (
	defaultReadLines = 200
	maxReadLines     = 800
	maxReadBytes     = 46 * 1024
)

// ErrBinaryFile indicates that a requested file contains NUL bytes.
var ErrBinaryFile = errors.New("binary file cannot be read as UTF-8 text")

// ReadOptions specifies parameters for ReadSlice.
type ReadOptions struct {
	CWD      string
	Path     string
	Start    int
	End      int
	Offset   int64
	Numbered bool
	SpillDir string
}

// ReadResult is the bounded line-slice response returned by ReadSlice.
type ReadResult struct {
	Path       string `json:"path"`
	Start      int    `json:"start"`
	End        int    `json:"end"`
	TotalLines int    `json:"total_lines"`
	Truncated  bool   `json:"truncated"`
	Offset     int64  `json:"offset,omitempty"`
	NextOffset int64  `json:"next_offset,omitempty"`
	NextLine   int    `json:"next_line,omitempty"`
	Content    string `json:"content"`
}

// ReadSlice reads a bounded line range or byte-offset continuation from a remote text file.
func ReadSlice(guard *pathguard.Guard, opts ReadOptions) (*ReadResult, error) {
	if opts.Offset < 0 {
		return nil, &ApplyError{Kind: ErrKindParse, Err: fmt.Errorf("invalid byte offset %d", opts.Offset)}
	}
	raw, err := readGuardedTextFile(guard, opts)
	if err != nil {
		return nil, err
	}
	lines := parseSourceFile(string(raw)).lineTexts()
	if opts.Offset > 0 {
		return readFromByteOffset(raw, len(lines), opts), nil
	}
	start, end, truncated, err := clampLineRange(len(lines), opts.Start, opts.End)
	if err != nil {
		return nil, err
	}
	if len(lines) == 0 || start > len(lines) {
		return &ReadResult{Path: opts.Path, Start: start, End: end, TotalLines: len(lines)}, nil
	}
	content, actualEnd, byteTrunc := formatSliceLines(lines, start, end, opts.Numbered)
	res := &ReadResult{
		Path:       opts.Path,
		Start:      start,
		End:        actualEnd,
		TotalLines: len(lines),
		Truncated:  truncated || byteTrunc,
		Content:    content,
	}
	if byteTrunc {
		res.NextOffset = byteOffsetAfterLine(raw, actualEnd)
	} else if res.Truncated && actualEnd < len(lines) {
		res.NextLine = actualEnd + 1
	}
	return res, nil
}

func readFromByteOffset(raw []byte, totalLines int, opts ReadOptions) *ReadResult {
	if opts.Offset >= int64(len(raw)) {
		return &ReadResult{Path: opts.Path, TotalLines: totalLines, Offset: opts.Offset}
	}
	startLine := 1 + bytes.Count(raw[:opts.Offset], []byte{'\n'})
	lines := parseSourceFile(string(raw[opts.Offset:])).lineTexts()
	if len(lines) == 0 {
		return &ReadResult{Path: opts.Path, TotalLines: totalLines, Offset: opts.Offset}
	}
	limit := len(lines)
	lineTrunc := false
	if limit > maxReadLines {
		limit = maxReadLines
		lineTrunc = true
	}
	content, relEnd, consumed, byteTrunc := formatSliceFromOffset(lines, startLine, limit, opts.Numbered)
	res := &ReadResult{
		Path:       opts.Path,
		Start:      startLine,
		End:        startLine + relEnd - 1,
		TotalLines: totalLines,
		Truncated:  lineTrunc || byteTrunc,
		Offset:     opts.Offset,
		Content:    content,
	}
	if byteTrunc {
		res.NextOffset = opts.Offset + int64(consumed)
	} else if res.Truncated && res.End < totalLines {
		res.NextLine = res.End + 1
	}
	return res
}

func readGuardedTextFile(guard *pathguard.Guard, opts ReadOptions) ([]byte, error) {
	if strings.TrimSpace(opts.Path) == "" {
		return nil, &ApplyError{Kind: ErrKindParse, Err: errors.New("path is required")}
	}
	canon, err := resolveReadPathWithSpill(guard, opts.CWD, opts.Path, opts.SpillDir)
	if err != nil {
		return nil, err
	}
	info, err := os.Stat(canon)
	if errors.Is(err, os.ErrNotExist) {
		return nil, &ApplyError{Kind: ErrKindNotFound, Err: fmt.Errorf("file not found: %s", opts.Path)}
	}
	if err != nil {
		return nil, &ApplyError{Kind: ErrKindIO, Err: err}
	}
	if info.IsDir() {
		return nil, &ApplyError{Kind: ErrKindParse, Err: fmt.Errorf("path is a directory: %s", opts.Path)}
	}
	raw, err := os.ReadFile(canon)
	if err != nil {
		return nil, &ApplyError{Kind: ErrKindIO, Err: err}
	}
	if isBinarySample(raw) {
		return nil, &ApplyError{Kind: ErrKindMatch, Err: ErrBinaryFile}
	}
	return raw, nil
}

func isBinarySample(raw []byte) bool {
	n := len(raw)
	if n > 8192 {
		n = 8192
	}
	return bytes.IndexByte(raw[:n], 0) >= 0
}

func clampLineRange(total, start, end int) (int, int, bool, error) {
	if start <= 0 {
		start = 1
	}
	if end <= 0 {
		end = start + defaultReadLines - 1
	}
	if end < start {
		return 0, 0, false, &ApplyError{Kind: ErrKindParse, Err: fmt.Errorf("invalid line range %d:%d", start, end)}
	}
	if total == 0 {
		return 0, 0, false, nil
	}
	if start > total {
		return start, total, false, nil
	}
	truncated := false
	if end-start+1 > maxReadLines {
		end = start + maxReadLines - 1
		truncated = true
	}
	if end > total {
		end = total
	}
	return start, end, truncated || end < total, nil
}

func formatSliceLines(lines []string, start, end int, numbered bool) (string, int, bool) {
	var b strings.Builder
	actualEnd := start - 1
	for i := start; i <= end; i++ {
		row := lines[i-1] + "\n"
		if numbered {
			row = fmt.Sprintf("%d: %s\n", i, lines[i-1])
		}
		if b.Len()+len(row) > maxReadBytes {
			return b.String(), actualEnd, true
		}
		b.WriteString(row)
		actualEnd = i
	}
	return b.String(), actualEnd, false
}
func resolveReadPathWithSpill(guard *pathguard.Guard, cwd, rawPath, spillDir string) (string, error) {
	if spillCanon, ok := matchSpillReadPath(rawPath, spillDir); ok {
		return spillCanon, nil
	}
	baseCWD, err := resolveBaseCWD(guard, cwd)
	if err != nil {
		return "", err
	}
	return resolveReadPath(guard, baseCWD, rawPath)
}

func matchSpillReadPath(rawPath, spillDir string) (string, bool) {
	if spillDir == "" || !filepath.IsAbs(rawPath) {
		return "", false
	}
	dirCanon, err := filepath.EvalSymlinks(spillDir)
	if err != nil {
		return "", false
	}
	fileCanon, err := filepath.EvalSymlinks(rawPath)
	if err != nil {
		return "", false
	}
	dirCanon = filepath.Clean(dirCanon)
	fileCanon = filepath.Clean(fileCanon)
	if runtime.GOOS == "windows" {
		d := strings.ToLower(dirCanon)
		f := strings.ToLower(fileCanon)
		if f == d || !strings.HasPrefix(f, strings.TrimRight(d, `\/`)+string(filepath.Separator)) {
			return "", false
		}
		return fileCanon, true
	}
	if fileCanon == dirCanon || !strings.HasPrefix(fileCanon, dirCanon+string(filepath.Separator)) {
		return "", false
	}
	return fileCanon, true
}

func formatSliceFromOffset(lines []string, startLine, limit int, numbered bool) (string, int, int, bool) {
	var b strings.Builder
	consumed := 0
	for i := 0; i < limit; i++ {
		lineNum := startLine + i
		row := lines[i] + "\n"
		if numbered {
			row = fmt.Sprintf("%d: %s\n", lineNum, lines[i])
		}
		if b.Len()+len(row) > maxReadBytes {
			return b.String(), i, consumed, true
		}
		b.WriteString(row)
		consumed += len(lines[i]) + 1
	}
	return b.String(), limit, consumed, false
}

func byteOffsetAfterLine(raw []byte, lineNum int) int64 {
	if lineNum <= 0 {
		return 0
	}
	seen := 0
	for i, b := range raw {
		if b == '\n' {
			seen++
			if seen == lineNum {
				return int64(i + 1)
			}
		}
	}
	return int64(len(raw))
}
