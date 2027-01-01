package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"
)

type cliReadResponse struct {
	Path       string `json:"path"`
	Start      int    `json:"start"`
	End        int    `json:"end"`
	TotalLines int    `json:"total_lines"`
	Truncated  bool   `json:"truncated"`
	Offset     int64  `json:"offset"`
	NextOffset int64  `json:"next_offset"`
	NextLine   int    `json:"next_line"`
	Content    string `json:"content"`
	Error      string `json:"error"`
}

type readCLIOpts struct {
	cwd        string
	targetPath string
	linesSpec  string
	startLine  int
	endLine    int
	offset     int64
	hasOffset  bool
	numbered   bool
	waitSec    int
}

func cmdReadFile(args []string) int {
	opts, err := parseReadArgs(args)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl read_file: %v\n", err)
		return 2
	}
	q, err := buildReadQuery(opts)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl read_file: %v\n", err)
		return 2
	}
	status, body, err := fetchReadWithWait(q, opts.waitSec)
	if err != nil {
		return writeCLIError("devctl read_file", err)
	}
	return printReadResult(status, body, "read_file", false)
}

func parseReadArgs(args []string) (readCLIOpts, error) {
	opts := readCLIOpts{numbered: true}
	for i := 0; i < len(args); i++ {
		next, err := applyReadArg(&opts, args, i)
		if err != nil {
			return opts, err
		}
		i = next
	}
	if opts.targetPath == "" {
		return opts, fmt.Errorf("remote file path is required")
	}
	return opts, nil
}

func applyReadArg(opts *readCLIOpts, args []string, i int) (int, error) {
	a := args[i]
	switch a {
	case "-C", "--cwd":
		return takeReadVal(args, i, "-C", func(v string) error { opts.cwd = normalizeRemotePath(v); return nil })
	case "--lines", "-L":
		return takeReadVal(args, i, "--lines", func(v string) error { opts.linesSpec = v; return nil })
	case "--start-line":
		return takeReadVal(args, i, "--start-line", func(v string) error { return parsePosInt(v, &opts.startLine, "--start-line") })
	case "--end-line":
		return takeReadVal(args, i, "--end-line", func(v string) error { return parsePosInt(v, &opts.endLine, "--end-line") })
	case "--offset":
		return takeReadVal(args, i, "--offset", func(v string) error { return parseOffset(v, opts) })
	case "-n", "--numbered":
		opts.numbered = true
		return i, nil
	case "-N", "--no-numbers":
		opts.numbered = false
		return i, nil
	case "--wait":
		return takeReadVal(args, i, "--wait", func(v string) error { return parsePosInt(v, &opts.waitSec, "--wait") })
	}
	if strings.HasPrefix(a, "-") {
		return i, fmt.Errorf("unknown flag %q", a)
	}
	if opts.targetPath != "" {
		return i, fmt.Errorf("unexpected argument %q", a)
	}
	opts.targetPath = normalizeRemotePath(a)
	return i, nil
}

func takeReadVal(args []string, i int, name string, set func(string) error) (int, error) {
	if i+1 >= len(args) {
		return i, fmt.Errorf("%s requires a value", name)
	}
	if err := set(args[i+1]); err != nil {
		return i, err
	}
	return i + 1, nil
}

func parsePosInt(raw string, dst *int, flagName string) error {
	n, err := strconv.Atoi(strings.TrimSpace(raw))
	if err != nil || n <= 0 {
		return fmt.Errorf("invalid %s %q (expected positive integer)", flagName, raw)
	}
	*dst = n
	return nil
}

func parseOffset(raw string, opts *readCLIOpts) error {
	n, err := strconv.ParseInt(strings.TrimSpace(raw), 10, 64)
	if err != nil || n < 0 {
		return fmt.Errorf("invalid --offset %q (expected non-negative byte offset)", raw)
	}
	opts.offset = n
	opts.hasOffset = true
	return nil
}

func buildReadQuery(opts readCLIOpts) (url.Values, error) {
	q := url.Values{}
	q.Set("path", opts.targetPath)
	if opts.cwd != "" {
		q.Set("cwd", opts.cwd)
	}
	if !opts.numbered {
		q.Set("numbered", "0")
	}
	if opts.hasOffset {
		if opts.linesSpec != "" || opts.startLine > 0 || opts.endLine > 0 {
			return nil, fmt.Errorf("cannot combine --offset with --lines, --start-line, or --end-line")
		}
		q.Set("offset", strconv.FormatInt(opts.offset, 10))
	}
	start, end := opts.startLine, opts.endLine
	if opts.linesSpec != "" {
		if opts.startLine > 0 || opts.endLine > 0 {
			return nil, fmt.Errorf("cannot combine --lines with --start-line or --end-line")
		}
		s, e, err := parseLineRangeSpec(opts.linesSpec)
		if err != nil {
			return nil, err
		}
		start, end = s, e
	}
	if start > 0 {
		q.Set("start", strconv.Itoa(start))
	}
	if end > 0 {
		q.Set("end", strconv.Itoa(end))
	}
	return q, nil
}

func printReadResult(status int, body []byte, opName string, legacyHeader bool) int {
	var resp cliReadResponse
	if err := json.Unmarshal(body, &resp); err != nil {
		fmt.Fprintf(os.Stderr, "devctl %s: HTTP %d: %s\n", opName, status, strings.TrimSpace(string(body)))
		return 1
	}
	if status != http.StatusOK {
		msg := resp.Error
		if msg == "" {
			msg = strings.TrimSpace(string(body))
		}
		fmt.Fprintf(os.Stderr, "devctl %s: %s\n", opName, msg)
		return 1
	}
	if legacyHeader {
		truncMark := ""
		if resp.Truncated {
			truncMark = " [truncated]"
		}
		fmt.Printf("[%s lines %d-%d/%d%s]\n", resp.Path, resp.Start, resp.End, resp.TotalLines, truncMark)
		fmt.Print(resp.Content)
		return 0
	}
	truncHint := ""
	if resp.Truncated {
		truncHint = formatTruncationHint(resp)
	}
	fmt.Printf("[%s lines %d-%d/%d%s]\n", resp.Path, resp.Start, resp.End, resp.TotalLines, truncHint)
	fmt.Print(resp.Content)
	return 0
}

func formatTruncationHint(resp cliReadResponse) string {
	if resp.NextOffset > 0 {
		return fmt.Sprintf(" [truncated; next: --offset %d]", resp.NextOffset)
	}
	if resp.NextLine > 0 {
		return fmt.Sprintf(" [truncated; next: --start-line %d]", resp.NextLine)
	}
	return " [truncated]"
}

func parseLineRangeSpec(spec string) (int, int, error) {
	sep := ":"
	if !strings.Contains(spec, ":") && strings.Contains(spec, "-") {
		sep = "-"
	}
	parts := strings.SplitN(spec, sep, 2)
	if len(parts) == 1 {
		n, err := strconv.Atoi(strings.TrimSpace(parts[0]))
		if err != nil || n <= 0 {
			return 0, 0, fmt.Errorf("invalid --lines %q (expected START:END)", spec)
		}
		return n, n, nil
	}
	start, err1 := strconv.Atoi(strings.TrimSpace(parts[0]))
	if err1 != nil || start <= 0 {
		return 0, 0, fmt.Errorf("invalid start line in %q", spec)
	}
	if strings.TrimSpace(parts[1]) == "" {
		return start, 0, nil
	}
	end, err2 := strconv.Atoi(strings.TrimSpace(parts[1]))
	if err2 != nil || end < start {
		return 0, 0, fmt.Errorf("invalid end line in %q", spec)
	}
	return start, end, nil
}

func readWaitPollPath(q url.Values) string {
	pollQ := make(url.Values, len(q)+1)
	for k, vs := range q {
		pollQ[k] = append([]string(nil), vs...)
	}
	pollQ.Set("wait_poll", "1")
	return "/v1/read?" + pollQ.Encode()
}

func fetchReadWithWait(q url.Values, waitSec int) (int, []byte, error) {
	path := "/v1/read?" + q.Encode()
	if waitSec <= 0 {
		status, body, _, err := poolJSONRequestWithOp(http.MethodGet, path, nil, "read_file")
		return status, body, err
	}
	status, body, _, lastDialMS, recordTiming, err := poolJSONRequestCore(http.MethodGet, path, nil, "read_file", true)
	defer func() {
		if recordTiming {
			recordCompletedTiming("read_file", lastDialMS)
		}
	}()
	if err != nil || status != http.StatusNotFound {
		return status, body, err
	}

	pollPath := readWaitPollPath(q)
	deadline := time.Now().Add(time.Duration(waitSec) * time.Second)
	backoff := 250 * time.Millisecond
	const maxBackoff = 2 * time.Second
	for time.Now().Before(deadline) {
		if sleep := min(backoff, time.Until(deadline)); sleep > 0 {
			time.Sleep(sleep)
		}
		backoff = min(backoff*2, maxBackoff)
		var dialMS int64
		var okTiming bool
		status, body, _, dialMS, okTiming, err = poolJSONRequestCore(http.MethodGet, pollPath, nil, "read_file", true)
		if okTiming {
			recordTiming = true
			lastDialMS = dialMS
		}
		if err != nil || status != http.StatusNotFound {
			return status, body, err
		}
	}
	return status, body, err
}
