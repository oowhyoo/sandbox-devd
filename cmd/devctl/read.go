package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
)

type cliReadResponse struct {
	Path       string `json:"path"`
	Start      int    `json:"start"`
	End        int    `json:"end"`
	TotalLines int    `json:"total_lines"`
	Truncated  bool   `json:"truncated"`
	Content    string `json:"content"`
	Error      string `json:"error"`
}

type readCLIOpts struct {
	cwd        string
	targetPath string
	linesSpec  string
	numbered   bool
}

func cmdRead(args []string) int {
	opts, err := parseReadArgs(args)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl read: %v\n", err)
		return 2
	}
	q, err := buildReadQuery(opts)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl read: %v\n", err)
		return 2
	}
	status, body, _, err := poolJSONRequestWithOp(http.MethodGet, "/v1/read?"+q.Encode(), nil, "read")
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl read: %v\n", err)
		return 1
	}
	return printReadResult(status, body)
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
		if i+1 >= len(args) {
			return i, fmt.Errorf("-C requires a directory")
		}
		opts.cwd = normalizeRemotePath(args[i+1])
		return i + 1, nil
	case "--lines", "-L":
		if i+1 >= len(args) {
			return i, fmt.Errorf("--lines requires START:END")
		}
		opts.linesSpec = args[i+1]
		return i + 1, nil
	case "-n", "--numbered":
		opts.numbered = true
		return i, nil
	case "-N", "--no-numbers":
		opts.numbered = false
		return i, nil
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

func buildReadQuery(opts readCLIOpts) (url.Values, error) {
	q := url.Values{}
	q.Set("path", opts.targetPath)
	if opts.cwd != "" {
		q.Set("cwd", opts.cwd)
	}
	if !opts.numbered {
		q.Set("numbered", "0")
	}
	if opts.linesSpec != "" {
		start, end, err := parseLineRangeSpec(opts.linesSpec)
		if err != nil {
			return nil, err
		}
		if start > 0 {
			q.Set("start", strconv.Itoa(start))
		}
		if end > 0 {
			q.Set("end", strconv.Itoa(end))
		}
	}
	return q, nil
}

func printReadResult(status int, body []byte) int {
	var resp cliReadResponse
	if err := json.Unmarshal(body, &resp); err != nil {
		fmt.Fprintf(os.Stderr, "devctl read: HTTP %d: %s\n", status, strings.TrimSpace(string(body)))
		return 1
	}
	if status != http.StatusOK {
		msg := resp.Error
		if msg == "" {
			msg = strings.TrimSpace(string(body))
		}
		fmt.Fprintf(os.Stderr, "devctl read: %s\n", msg)
		return 1
	}
	truncMark := ""
	if resp.Truncated {
		truncMark = " [truncated]"
	}
	fmt.Printf("[%s lines %d-%d/%d%s]\n", resp.Path, resp.Start, resp.End, resp.TotalLines, truncMark)
	fmt.Print(resp.Content)
	return 0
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
