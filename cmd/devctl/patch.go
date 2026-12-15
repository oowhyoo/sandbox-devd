package main

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
)

type cliPatchRequest struct {
	CWD    string `json:"cwd,omitempty"`
	Patch  string `json:"patch"`
	DryRun bool   `json:"dry_run,omitempty"`
}

type cliPatchFileResult struct {
	Op     string `json:"op"`
	Path   string `json:"path"`
	MoveTo string `json:"move_to,omitempty"`
	Diff   string `json:"diff,omitempty"`
}

type cliPatchResponse struct {
	DryRun bool                 `json:"dry_run"`
	Files  []cliPatchFileResult `json:"files"`
	Error  string               `json:"error"`
}

type patchCLIOpts struct {
	cwd      string
	filePath string
	dryRun   bool
}

func cmdPatch(args []string) int {
	opts, err := parsePatchArgs(args)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl patch: %v\n", err)
		return 2
	}
	patchBody, code := readPatchInput(opts.filePath)
	if code != 0 {
		return code
	}
	req := cliPatchRequest{CWD: opts.cwd, Patch: patchBody, DryRun: opts.dryRun}
	status, body, _, err := poolJSONRequestWithOp(http.MethodPost, "/v1/patch", req, "patch")
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl patch: %v\n", err)
		return 1
	}
	return printPatchResult(status, body)
}

func parsePatchArgs(args []string) (patchCLIOpts, error) {
	var opts patchCLIOpts
	for i := 0; i < len(args); i++ {
		a := args[i]
		switch a {
		case "-C", "--cwd":
			if i+1 >= len(args) {
				return opts, fmt.Errorf("-C requires a directory")
			}
			i++
			opts.cwd = normalizeRemotePath(args[i])
		case "-f", "--file":
			if i+1 >= len(args) {
				return opts, fmt.Errorf("-f requires a local patch file path")
			}
			i++
			opts.filePath = args[i]
		case "--dry-run":
			opts.dryRun = true
		default:
			if strings.HasPrefix(a, "-") {
				return opts, fmt.Errorf("unknown flag %q", a)
			}
			if opts.filePath != "" {
				return opts, fmt.Errorf("unexpected argument %q", a)
			}
			opts.filePath = a
		}
	}
	return opts, nil
}

func readPatchInput(filePath string) (string, int) {
	var raw []byte
	var err error
	if filePath != "" && filePath != "-" {
		raw, err = os.ReadFile(filePath)
	} else {
		if stdinIsTTY() {
			fmt.Fprintln(os.Stderr, "devctl patch: provide -f <local_patch_file> or pipe patch on stdin")
			return "", 2
		}
		raw, err = io.ReadAll(os.Stdin)
	}
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl patch: %v\n", err)
		return "", 1
	}
	if strings.TrimSpace(string(raw)) == "" {
		fmt.Fprintln(os.Stderr, "devctl patch: empty patch input")
		return "", 2
	}
	return string(raw), 0
}

func printPatchResult(status int, body []byte) int {
	var resp cliPatchResponse
	if err := json.Unmarshal(body, &resp); err != nil {
		fmt.Fprintf(os.Stderr, "devctl patch: HTTP %d: %s\n", status, strings.TrimSpace(string(body)))
		return 1
	}
	if status != http.StatusOK {
		msg := resp.Error
		if msg == "" {
			msg = strings.TrimSpace(string(body))
		}
		fmt.Fprintf(os.Stderr, "devctl patch: %s\n", msg)
		return 1
	}
	prefix := ""
	if resp.DryRun {
		prefix = "[dry-run] "
	}
	for _, f := range resp.Files {
		if f.MoveTo != "" {
			fmt.Printf("%s%s %s -> %s\n", prefix, f.Op, f.Path, f.MoveTo)
		} else {
			fmt.Printf("%s%s %s\n", prefix, f.Op, f.Path)
		}
		fmt.Print(f.Diff)
	}
	return 0
}
