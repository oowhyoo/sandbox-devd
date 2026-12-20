package main

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
)

type writeCLIOpts struct {
	cwd        string
	targetPath string
	overwrite  bool
	appendMode bool
	content    string
	hasContent bool
	filePath   string
	useStdin   bool
}

type cliWriteRequest struct {
	CWD       string `json:"cwd,omitempty"`
	Path      string `json:"path"`
	Content   string `json:"content"`
	Overwrite bool   `json:"overwrite,omitempty"`
	Append    bool   `json:"append,omitempty"`
}

type cliWriteResponse struct {
	Path  string `json:"path"`
	Mode  string `json:"mode"`
	Bytes int    `json:"bytes"`
	Lines int    `json:"lines"`
	Error string `json:"error"`
}

func cmdWriteFile(args []string) int {
	opts, err := parseWriteArgs(args)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl write_file: %v\n", err)
		return 2
	}
	content, err := readWriteContent(opts)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl write_file: %v\n", err)
		return 2
	}
	req := cliWriteRequest{
		CWD:       opts.cwd,
		Path:      opts.targetPath,
		Content:   content,
		Overwrite: opts.overwrite,
		Append:    opts.appendMode,
	}
	status, body, _, err := poolJSONRequestWithOp(http.MethodPost, "/v1/write", req, "write_file")
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl write_file: %v\n", err)
		return 1
	}
	return printWriteResult(status, body)
}

func parseWriteArgs(args []string) (writeCLIOpts, error) {
	var opts writeCLIOpts
	for i := 0; i < len(args); i++ {
		next, err := applyWriteArg(&opts, args, i)
		if err != nil {
			return opts, err
		}
		i = next
	}
	if err := validateWriteOpts(opts); err != nil {
		return opts, err
	}
	return opts, nil
}

func applyWriteArg(opts *writeCLIOpts, args []string, i int) (int, error) {
	a := args[i]
	switch a {
	case "-C", "--cwd":
		return takeWriteFlagVal(args, i, "-C", func(v string) { opts.cwd = normalizeRemotePath(v) })
	case "--content":
		return takeWriteFlagVal(args, i, "--content", func(v string) { opts.content = v; opts.hasContent = true })
	case "-f", "--file":
		return takeWriteFlagVal(args, i, "-f", func(v string) { opts.filePath = v })
	case "--stdin":
		opts.useStdin = true
		return i, nil
	case "--overwrite":
		opts.overwrite = true
		return i, nil
	case "--append":
		opts.appendMode = true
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

func takeWriteFlagVal(args []string, i int, name string, set func(string)) (int, error) {
	if i+1 >= len(args) {
		return i, fmt.Errorf("%s requires a value", name)
	}
	set(args[i+1])
	return i + 1, nil
}

func validateWriteOpts(opts writeCLIOpts) error {
	if opts.targetPath == "" {
		return fmt.Errorf("remote file path is required")
	}
	if opts.overwrite && opts.appendMode {
		return fmt.Errorf("--overwrite and --append are mutually exclusive")
	}
	sources := 0
	if opts.hasContent {
		sources++
	}
	if opts.filePath != "" {
		sources++
	}
	if opts.useStdin {
		sources++
	}
	if sources > 1 {
		return fmt.Errorf("specify only one of --content, -f, or --stdin")
	}
	return nil
}

func readWriteContent(opts writeCLIOpts) (string, error) {
	if opts.hasContent {
		return opts.content, nil
	}
	if opts.filePath != "" {
		raw, err := os.ReadFile(opts.filePath)
		if err != nil {
			return "", err
		}
		return string(raw), nil
	}
	if !opts.useStdin && stdinIsTTY() {
		return "", fmt.Errorf("provide --content, -f FILE, or pipe content via stdin")
	}
	raw, err := io.ReadAll(os.Stdin)
	if err != nil {
		return "", err
	}
	return string(raw), nil
}

func httpErrorExitCode(status int) int {
	if status == http.StatusBadRequest {
		return 2
	}
	return 1
}

func printWriteResult(status int, body []byte) int {
	var resp cliWriteResponse
	if err := json.Unmarshal(body, &resp); err != nil {
		fmt.Fprintf(os.Stderr, "devctl write_file: HTTP %d: %s\n", status, strings.TrimSpace(string(body)))
		return httpErrorExitCode(status)
	}
	if status != http.StatusOK {
		msg := resp.Error
		if msg == "" {
			msg = strings.TrimSpace(string(body))
		}
		fmt.Fprintf(os.Stderr, "devctl write_file: %s\n", msg)
		return httpErrorExitCode(status)
	}
	fmt.Printf("%s %s (%d bytes, %d lines)\n", resp.Mode, resp.Path, resp.Bytes, resp.Lines)
	return 0
}
