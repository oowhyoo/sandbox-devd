package main

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
)

const (
	srSearchMarker  = "<<<<<<< SEARCH"
	srDividerMarker = "======="
	srReplaceMarker = ">>>>>>> REPLACE"
)

type editCLIOpts struct {
	cwd            string
	targetPath     string
	target         string
	hasTarget      bool
	replacement    string
	hasReplacement bool
	allowAll       bool
	dryRun         bool
	filePath       string
}

type cliEditBlock struct {
	Target      string `json:"target"`
	Replacement string `json:"replacement"`
	AllowAll    bool   `json:"allow_all,omitempty"`
}

type cliEditRequest struct {
	CWD    string         `json:"cwd,omitempty"`
	Path   string         `json:"path"`
	Edits  []cliEditBlock `json:"edits"`
	DryRun bool           `json:"dry_run,omitempty"`
}

type cliEditResponse struct {
	Path             string `json:"path"`
	Applied          int    `json:"applied"`
	Diff             string `json:"diff"`
	Error            string `json:"error"`
	NearestStartLine int    `json:"nearest_start_line"`
	NearestSnippet   string `json:"nearest_snippet"`
}

func cmdEditFile(args []string) int {
	opts, err := parseEditArgs(args)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl edit_file: %v\n", err)
		return 2
	}
	edits, err := buildEditBlocks(opts)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl edit_file: %v\n", err)
		return 2
	}
	req := cliEditRequest{
		CWD:    opts.cwd,
		Path:   opts.targetPath,
		Edits:  edits,
		DryRun: opts.dryRun,
	}
	status, body, _, err := poolJSONRequestWithOp(http.MethodPost, "/v1/edit", req, "edit_file")
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl edit_file: %v\n", err)
		return 1
	}
	return printEditResult(status, body, opts.dryRun)
}

func parseEditArgs(args []string) (editCLIOpts, error) {
	var opts editCLIOpts
	for i := 0; i < len(args); i++ {
		next, err := applyEditArg(&opts, args, i)
		if err != nil {
			return opts, err
		}
		i = next
	}
	if err := validateEditCLIOpts(opts); err != nil {
		return opts, err
	}
	return opts, nil
}

func applyEditArg(opts *editCLIOpts, args []string, i int) (int, error) {
	a := args[i]
	switch a {
	case "-C", "--cwd":
		return takeWriteFlagVal(args, i, "-C", func(v string) { opts.cwd = normalizeRemotePath(v) })
	case "--target":
		return takeWriteFlagVal(args, i, "--target", func(v string) { opts.target = v; opts.hasTarget = true })
	case "--replacement":
		return takeWriteFlagVal(args, i, "--replacement", func(v string) { opts.replacement = v; opts.hasReplacement = true })
	case "-f", "--file":
		return takeWriteFlagVal(args, i, "-f", func(v string) { opts.filePath = v })
	case "--all":
		opts.allowAll = true
		return i, nil
	case "--dry-run":
		opts.dryRun = true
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

func validateEditCLIOpts(opts editCLIOpts) error {
	if opts.targetPath == "" {
		return fmt.Errorf("remote file path is required")
	}
	inline := opts.hasTarget || opts.hasReplacement
	if inline && opts.filePath != "" {
		return fmt.Errorf("cannot combine --target/--replacement with -f")
	}
	if opts.hasTarget != opts.hasReplacement {
		return fmt.Errorf("--target and --replacement must be specified together")
	}
	if opts.hasTarget && opts.target == "" {
		return fmt.Errorf("--target must not be empty")
	}
	return nil
}

func buildEditBlocks(opts editCLIOpts) ([]cliEditBlock, error) {
	if opts.hasTarget {
		return []cliEditBlock{{
			Target:      opts.target,
			Replacement: opts.replacement,
			AllowAll:    opts.allowAll,
		}}, nil
	}
	raw, err := readEditBlockInput(opts.filePath)
	if err != nil {
		return nil, err
	}
	return parseSearchReplaceBlocks(raw, opts.allowAll)
}

func readEditBlockInput(filePath string) (string, error) {
	if filePath != "" {
		raw, err := os.ReadFile(filePath)
		if err != nil {
			return "", err
		}
		return string(raw), nil
	}
	if stdinIsTTY() {
		return "", fmt.Errorf("provide --target/--replacement, -f FILE, or pipe SEARCH/REPLACE blocks via stdin")
	}
	raw, err := io.ReadAll(os.Stdin)
	if err != nil {
		return "", err
	}
	return string(raw), nil
}

type srState int

const (
	srOutside srState = iota
	srInSearch
	srInReplace
)

func parseSearchReplaceBlocks(input string, allowAll bool) ([]cliEditBlock, error) {
	lines := strings.Split(strings.ReplaceAll(input, "\r\n", "\n"), "\n")
	if len(lines) > 0 && lines[len(lines)-1] == "" {
		lines = lines[:len(lines)-1]
	}
	p := &srParser{state: srOutside, allowAll: allowAll}
	for idx, line := range lines {
		if err := p.step(idx+1, line); err != nil {
			return nil, err
		}
	}
	if p.state != srOutside {
		return nil, fmt.Errorf("malformed SEARCH/REPLACE block: missing %s", srReplaceMarker)
	}
	if len(p.blocks) == 0 {
		return nil, fmt.Errorf("no SEARCH/REPLACE blocks found")
	}
	return p.blocks, nil
}

type srParser struct {
	state    srState
	allowAll bool
	blocks   []cliEditBlock
	search   []string
	replace  []string
}

func (p *srParser) step(lineNo int, line string) error {
	switch p.state {
	case srOutside:
		return p.stepOutside(lineNo, line)
	case srInSearch:
		return p.stepSearch(lineNo, line)
	case srInReplace:
		return p.stepReplace(lineNo, line)
	default:
		return fmt.Errorf("invalid parser state")
	}
}

func (p *srParser) stepOutside(lineNo int, line string) error {
	if line == srSearchMarker {
		p.state = srInSearch
		p.search = nil
		p.replace = nil
		return nil
	}
	if strings.TrimSpace(line) == "" {
		return nil
	}
	return fmt.Errorf("unexpected text outside SEARCH/REPLACE block at line %d: %q", lineNo, line)
}

func (p *srParser) stepSearch(lineNo int, line string) error {
	if line == srDividerMarker {
		if len(p.search) == 0 {
			return fmt.Errorf("malformed SEARCH/REPLACE block at line %d: empty SEARCH section", lineNo)
		}
		p.state = srInReplace
		return nil
	}
	if line == srSearchMarker || line == srReplaceMarker {
		return fmt.Errorf("malformed SEARCH/REPLACE block at line %d: expected %s", lineNo, srDividerMarker)
	}
	p.search = append(p.search, line)
	return nil
}

func (p *srParser) stepReplace(lineNo int, line string) error {
	if line == srReplaceMarker {
		p.blocks = append(p.blocks, cliEditBlock{
			Target:      strings.Join(p.search, "\n"),
			Replacement: strings.Join(p.replace, "\n"),
			AllowAll:    p.allowAll,
		})
		p.state = srOutside
		return nil
	}
	if line == srSearchMarker || line == srDividerMarker {
		return fmt.Errorf("malformed SEARCH/REPLACE block at line %d: expected %s", lineNo, srReplaceMarker)
	}
	p.replace = append(p.replace, line)
	return nil
}

func printEditResult(status int, body []byte, dryRun bool) int {
	var resp cliEditResponse
	if err := json.Unmarshal(body, &resp); err != nil {
		fmt.Fprintf(os.Stderr, "devctl edit_file: HTTP %d: %s\n", status, strings.TrimSpace(string(body)))
		return httpErrorExitCode(status)
	}
	if status != http.StatusOK {
		msg := resp.Error
		if msg == "" {
			msg = strings.TrimSpace(string(body))
		}
		fmt.Fprintf(os.Stderr, "devctl edit_file: %s\n", msg)
		if resp.NearestSnippet != "" {
			fmt.Fprintf(os.Stderr, "%s\n", resp.NearestSnippet)
		}
		return httpErrorExitCode(status)
	}
	if dryRun {
		fmt.Printf("[dry-run] %s (%d edit(s))\n", resp.Path, resp.Applied)
	} else {
		fmt.Printf("edited %s (%d edit(s))\n", resp.Path, resp.Applied)
	}
	if resp.Diff != "" {
		fmt.Print(resp.Diff)
	}
	return 0
}
