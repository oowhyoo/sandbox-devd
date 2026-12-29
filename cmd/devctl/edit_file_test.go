package main

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

func captureEditStreams(t *testing.T, fn func() int) (int, string, string) {
	t.Helper()
	oldOut, oldErr := os.Stdout, os.Stderr
	outR, outW, err := os.Pipe()
	if err != nil {
		t.Fatalf("stdout pipe: %v", err)
	}
	errR, errW, err := os.Pipe()
	if err != nil {
		t.Fatalf("stderr pipe: %v", err)
	}
	os.Stdout, os.Stderr = outW, errW
	code := fn()
	_ = outW.Close()
	_ = errW.Close()
	os.Stdout, os.Stderr = oldOut, oldErr
	outBytes, _ := io.ReadAll(outR)
	errBytes, _ := io.ReadAll(errR)
	_ = outR.Close()
	_ = errR.Close()
	return code, string(outBytes), string(errBytes)
}

func TestEditFileParseArgs(t *testing.T) {
	t.Setenv("DEVCTL_AUTO_TILDE", "0")

	t.Run("inline flags with cwd all and dry-run", func(t *testing.T) {
		opts, err := parseEditArgs([]string{
			"-C", "projects/app",
			"--target", "oldVal",
			"--replacement", "newVal",
			"--all",
			"--dry-run",
			"main.go",
		})
		if err != nil {
			t.Fatalf("parseEditArgs: %v", err)
		}
		want := editCLIOpts{
			cwd:            "projects/app",
			targetPath:     "main.go",
			target:         "oldVal",
			hasTarget:      true,
			replacement:    "newVal",
			hasReplacement: true,
			allowAll:       true,
			dryRun:         true,
		}
		if opts != want {
			t.Fatalf("got %+v, want %+v", opts, want)
		}
	})

	t.Run("long flags file input and empty replacement deletion", func(t *testing.T) {
		optsFile, err := parseEditArgs([]string{"--cwd", "sub", "src/a.go", "--file", "/tmp/edits.txt", "--dry-run"})
		if err != nil {
			t.Fatalf("parseEditArgs --file: %v", err)
		}
		if optsFile.cwd != "sub" || optsFile.targetPath != "src/a.go" || optsFile.filePath != "/tmp/edits.txt" || !optsFile.dryRun {
			t.Fatalf("unexpected optsFile: %+v", optsFile)
		}

		optsDel, err := parseEditArgs([]string{"a.go", "--target", "remove-me", "--replacement", ""})
		if err != nil {
			t.Fatalf("parseEditArgs empty replacement: %v", err)
		}
		if !optsDel.hasTarget || !optsDel.hasReplacement || optsDel.replacement != "" {
			t.Fatalf("unexpected optsDel: %+v", optsDel)
		}
	})

	errCases := []struct {
		name    string
		args    []string
		wantErr string
	}{
		{name: "no args", args: nil, wantErr: "remote file path is required"},
		{name: "missing path with flags", args: []string{"--target", "a", "--replacement", "b"}, wantErr: "remote file path is required"},
		{name: "unknown flag", args: []string{"--unknown", "a.go"}, wantErr: "unknown flag"},
		{name: "extra positional arg", args: []string{"a.go", "b.go"}, wantErr: "unexpected argument"},
		{name: "missing -C value", args: []string{"-C"}, wantErr: "-C requires a value"},
		{name: "missing --target value", args: []string{"a.go", "--target"}, wantErr: "--target requires a value"},
		{name: "missing --replacement value", args: []string{"a.go", "--replacement"}, wantErr: "--replacement requires a value"},
		{name: "missing -f value", args: []string{"a.go", "-f"}, wantErr: "-f requires a value"},
		{name: "combine target and file", args: []string{"a.go", "--target", "a", "--replacement", "b", "-f", "e.txt"}, wantErr: "cannot combine"},
		{name: "target without replacement", args: []string{"a.go", "--target", "a"}, wantErr: "must be specified together"},
		{name: "replacement without target", args: []string{"a.go", "--replacement", "b"}, wantErr: "must be specified together"},
		{name: "empty target", args: []string{"a.go", "--target", "", "--replacement", "b"}, wantErr: "--target must not be empty"},
	}
	for _, tc := range errCases {
		t.Run("error/"+tc.name, func(t *testing.T) {
			_, err := parseEditArgs(tc.args)
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("parseEditArgs(%v) err = %v, want substring %q", tc.args, err, tc.wantErr)
			}
		})
	}
}

func TestEditFileParseSearchReplaceBlocks(t *testing.T) {
	t.Run("single and multiple blocks with CRLF and deletion", func(t *testing.T) {
		input := "\r\n<<<<<<< SEARCH\r\nline1\r\nline2\r\n=======\r\nnew1\r\nnew2\r\n>>>>>>> REPLACE\r\n  \r\n<<<<<<< SEARCH\r\ndelete-me\r\n=======\r\n>>>>>>> REPLACE"
		blocks, err := parseSearchReplaceBlocks(input, true)
		if err != nil {
			t.Fatalf("parseSearchReplaceBlocks: %v", err)
		}
		want := []cliEditBlock{
			{Target: "line1\nline2", Replacement: "new1\nnew2", AllowAll: true},
			{Target: "delete-me", Replacement: "", AllowAll: true},
		}
		if !reflect.DeepEqual(blocks, want) {
			t.Fatalf("got %+v, want %+v", blocks, want)
		}
	})

	errCases := []struct {
		name    string
		input   string
		wantErr string
	}{
		{name: "empty input", input: "", wantErr: "no SEARCH/REPLACE blocks found"},
		{name: "whitespace only", input: "   \n\t\n", wantErr: "no SEARCH/REPLACE blocks found"},
		{name: "stray text outside block", input: "hello\n<<<<<<< SEARCH\na\n=======\nb\n>>>>>>> REPLACE\n", wantErr: "unexpected text outside SEARCH/REPLACE block at line 1"},
		{name: "empty search section", input: "<<<<<<< SEARCH\n=======\nb\n>>>>>>> REPLACE\n", wantErr: "empty SEARCH section"},
		{name: "nested search marker", input: "<<<<<<< SEARCH\na\n<<<<<<< SEARCH\nb\n=======\nc\n>>>>>>> REPLACE\n", wantErr: "expected ======="},
		{name: "replace marker before divider", input: "<<<<<<< SEARCH\na\n>>>>>>> REPLACE\n", wantErr: "expected ======="},
		{name: "divider inside replace", input: "<<<<<<< SEARCH\na\n=======\nb\n=======\nc\n>>>>>>> REPLACE\n", wantErr: "expected >>>>>>> REPLACE"},
		{name: "search marker inside replace", input: "<<<<<<< SEARCH\na\n=======\nb\n<<<<<<< SEARCH\n", wantErr: "expected >>>>>>> REPLACE"},
		{name: "unterminated search block", input: "<<<<<<< SEARCH\na\n", wantErr: "missing >>>>>>> REPLACE"},
		{name: "unterminated replace block", input: "<<<<<<< SEARCH\na\n=======\nb\n", wantErr: "missing >>>>>>> REPLACE"},
	}
	for _, tc := range errCases {
		t.Run("error/"+tc.name, func(t *testing.T) {
			_, err := parseSearchReplaceBlocks(tc.input, false)
			if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
				t.Fatalf("parseSearchReplaceBlocks(%q) err = %v, want substring %q", tc.input, err, tc.wantErr)
			}
		})
	}
}

func TestEditFileBuildEditBlocks(t *testing.T) {
	t.Run("inline block", func(t *testing.T) {
		blocks, err := buildEditBlocks(editCLIOpts{
			targetPath:     "a.go",
			target:         "foo",
			hasTarget:      true,
			replacement:    "bar",
			hasReplacement: true,
			allowAll:       true,
		})
		if err != nil {
			t.Fatalf("buildEditBlocks inline: %v", err)
		}
		want := []cliEditBlock{{Target: "foo", Replacement: "bar", AllowAll: true}}
		if !reflect.DeepEqual(blocks, want) {
			t.Fatalf("got %+v, want %+v", blocks, want)
		}
	})

	t.Run("file input", func(t *testing.T) {
		editFile := filepath.Join(t.TempDir(), "edits.txt")
		content := "<<<<<<< SEARCH\nalpha\n=======\nbeta\n>>>>>>> REPLACE\n"
		if err := os.WriteFile(editFile, []byte(content), 0o600); err != nil {
			t.Fatalf("write temp edit file: %v", err)
		}
		blocks, err := buildEditBlocks(editCLIOpts{targetPath: "a.go", filePath: editFile})
		if err != nil {
			t.Fatalf("buildEditBlocks file: %v", err)
		}
		want := []cliEditBlock{{Target: "alpha", Replacement: "beta", AllowAll: false}}
		if !reflect.DeepEqual(blocks, want) {
			t.Fatalf("got %+v, want %+v", blocks, want)
		}
	})

	t.Run("missing file returns error", func(t *testing.T) {
		missing := filepath.Join(t.TempDir(), "does-not-exist.txt")
		if _, err := buildEditBlocks(editCLIOpts{targetPath: "a.go", filePath: missing}); err == nil {
			t.Fatalf("expected error for missing file")
		}
	})

	t.Run("piped stdin input", func(t *testing.T) {
		oldStdin := os.Stdin
		r, w, err := os.Pipe()
		if err != nil {
			t.Fatalf("stdin pipe: %v", err)
		}
		defer func() {
			os.Stdin = oldStdin
			_ = r.Close()
		}()
		_, _ = io.WriteString(w, "<<<<<<< SEARCH\nold\n=======\nnew\n>>>>>>> REPLACE\n")
		_ = w.Close()
		os.Stdin = r

		blocks, err := buildEditBlocks(editCLIOpts{targetPath: "a.go", allowAll: true})
		if err != nil {
			t.Fatalf("buildEditBlocks stdin: %v", err)
		}
		want := []cliEditBlock{{Target: "old", Replacement: "new", AllowAll: true}}
		if !reflect.DeepEqual(blocks, want) {
			t.Fatalf("got %+v, want %+v", blocks, want)
		}
	})
}

func TestEditFilePrintEditResult(t *testing.T) {
	t.Run("dry-run success with diff", func(t *testing.T) {
		body := []byte(`{"path":"cmd/a.go","applied":2,"diff":"--- a\n+++ b\n-old\n+new\n"}`)
		code, stdout, stderr := captureEditStreams(t, func() int {
			return printEditResult(http.StatusOK, body, true)
		})
		if code != 0 || stderr != "" {
			t.Fatalf("code=%d stderr=%q, want 0 and empty", code, stderr)
		}
		want := "[dry-run] cmd/a.go (2 edit(s))\n--- a\n+++ b\n-old\n+new\n"
		if stdout != want {
			t.Fatalf("stdout = %q, want %q", stdout, want)
		}
	})

	t.Run("apply success without diff", func(t *testing.T) {
		body := []byte(`{"path":"cmd/a.go","applied":1}`)
		code, stdout, stderr := captureEditStreams(t, func() int {
			return printEditResult(http.StatusOK, body, false)
		})
		if code != 0 || stderr != "" {
			t.Fatalf("code=%d stderr=%q, want 0 and empty", code, stderr)
		}
		want := "edited cmd/a.go (1 edit(s))\n"
		if stdout != want {
			t.Fatalf("stdout = %q, want %q", stdout, want)
		}
	})

	t.Run("http 400 with error and nearest snippet", func(t *testing.T) {
		body := []byte(`{"error":"target not found","nearest_start_line":10,"nearest_snippet":"10: func foo() {}"}`)
		code, stdout, stderr := captureEditStreams(t, func() int {
			return printEditResult(http.StatusBadRequest, body, false)
		})
		if code != 2 || stdout != "" {
			t.Fatalf("code=%d stdout=%q, want 2 and empty", code, stdout)
		}
		if !strings.Contains(stderr, "devctl edit_file: target not found") || !strings.Contains(stderr, "10: func foo() {}") {
			t.Fatalf("unexpected stderr: %q", stderr)
		}
	})

	t.Run("http 500 with empty error falls back to body", func(t *testing.T) {
		body := []byte(`{"path":"cmd/a.go"}`)
		code, _, stderr := captureEditStreams(t, func() int {
			return printEditResult(http.StatusInternalServerError, body, false)
		})
		if code != 1 {
			t.Fatalf("code=%d, want 1", code)
		}
		if !strings.Contains(stderr, `devctl edit_file: {"path":"cmd/a.go"}`) {
			t.Fatalf("unexpected stderr: %q", stderr)
		}
	})

	t.Run("non-json error body preserves status exit code", func(t *testing.T) {
		code400, _, stderr400 := captureEditStreams(t, func() int {
			return printEditResult(http.StatusBadRequest, []byte("bad payload\n"), false)
		})
		if code400 != 2 || !strings.Contains(stderr400, "HTTP 400: bad payload") {
			t.Fatalf("400 non-json: code=%d stderr=%q", code400, stderr400)
		}

		code502, _, stderr502 := captureEditStreams(t, func() int {
			return printEditResult(http.StatusBadGateway, []byte("bad gateway"), false)
		})
		if code502 != 1 || !strings.Contains(stderr502, "HTTP 502: bad gateway") {
			t.Fatalf("502 non-json: code=%d stderr=%q", code502, stderr502)
		}
	})
}

func TestEditFileCommandDryRunAndErrors(t *testing.T) {
	t.Setenv("DEVCTL_AUTO_TILDE", "0")

	t.Run("invalid args exit 2 without network", func(t *testing.T) {
		code, stdout, stderr := captureEditStreams(t, func() int {
			return cmdEditFile([]string{"--target", "only-target", "a.go"})
		})
		if code != 2 || stdout != "" || !strings.Contains(stderr, "must be specified together") {
			t.Fatalf("got code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
	})

	t.Run("invalid edit block file exits 2 without network", func(t *testing.T) {
		badFile := filepath.Join(t.TempDir(), "bad.txt")
		if err := os.WriteFile(badFile, []byte("not a valid block\n"), 0o600); err != nil {
			t.Fatalf("write bad file: %v", err)
		}
		code, stdout, stderr := captureEditStreams(t, func() int {
			return cmdEditFile([]string{"-f", badFile, "a.go"})
		})
		if code != 2 || stdout != "" || !strings.Contains(stderr, "unexpected text outside SEARCH/REPLACE block") {
			t.Fatalf("got code=%d stdout=%q stderr=%q", code, stdout, stderr)
		}
	})

	t.Run("dry-run sends dry_run true to /v1/edit and prints preview", func(t *testing.T) {
		var gotReq cliEditRequest
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.URL.Path == "/v1/health" {
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, `{"ok":true}`)
				return
			}
			if r.Method != http.MethodPost || r.URL.Path != "/v1/edit" {
				http.Error(w, "unexpected route", http.StatusNotFound)
				return
			}
			if err := json.NewDecoder(r.Body).Decode(&gotReq); err != nil {
				http.Error(w, err.Error(), http.StatusBadRequest)
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(cliEditResponse{
				Path:    gotReq.Path,
				Applied: len(gotReq.Edits),
				Diff:    "-old\n+new\n",
			})
		}))
		defer srv.Close()

		cfgFile := filepath.Join(t.TempDir(), "client.json")
		rawCfg := `{"base_url":"` + srv.URL + `","token":"tok"}`
		if err := os.WriteFile(cfgFile, []byte(rawCfg), 0o600); err != nil {
			t.Fatalf("write config: %v", err)
		}
		t.Setenv("DEVCTL_CONFIG", cfgFile)
		t.Setenv("DEVCTL_STATE_DIR", t.TempDir())
		t.Setenv("DEVCTL_NO_SELF_UPDATE", "1")
		t.Setenv("XDG_CACHE_HOME", t.TempDir())

		doneCh := make(chan int, 1)
		go func() { doneCh <- runPoolDaemon() }()
		waitForPoolPing(t, 2*time.Second)
		t.Cleanup(func() {
			_ = stopPoolDaemon()
			select {
			case <-doneCh:
			case <-time.After(2 * time.Second):
			}
		})

		code, stdout, stderr := captureEditStreams(t, func() int {
			return cmdEditFile([]string{
				"-C", "repo",
				"--target", "old",
				"--replacement", "new",
				"--all",
				"--dry-run",
				"cmd/devctl/edit_file.go",
			})
		})
		if code != 0 || stderr != "" {
			t.Fatalf("cmdEditFile dry-run: code=%d stderr=%q", code, stderr)
		}
		if !gotReq.DryRun || gotReq.CWD != "repo" || gotReq.Path != "cmd/devctl/edit_file.go" {
			t.Fatalf("unexpected request: %+v", gotReq)
		}
		wantEdits := []cliEditBlock{{Target: "old", Replacement: "new", AllowAll: true}}
		if !reflect.DeepEqual(gotReq.Edits, wantEdits) {
			t.Fatalf("got edits %+v, want %+v", gotReq.Edits, wantEdits)
		}
		wantOut := "[dry-run] cmd/devctl/edit_file.go (1 edit(s))\n-old\n+new\n"
		if stdout != wantOut {
			t.Fatalf("stdout = %q, want %q", stdout, wantOut)
		}
	})
}
