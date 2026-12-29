package main

import (
	"io"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"
)

func TestRewriteLeadingCWDSubcommand(t *testing.T) {
	cases := []struct {
		name     string
		argv     []string
		wantSub  string
		wantRest []string
		wantOK   bool
	}{
		{
			name:     "push",
			argv:     []string{"-C", "projects/app", "push", "/tmp/a.txt", "sub/a.txt"},
			wantSub:  "push",
			wantRest: []string{"-C", "projects/app", "/tmp/a.txt", "sub/a.txt"},
			wantOK:   true,
		},
		{
			name:     "pull",
			argv:     []string{"-C", "projects/app", "pull", "README.md", "/tmp/README.md"},
			wantSub:  "pull",
			wantRest: []string{"-C", "projects/app", "README.md", "/tmp/README.md"},
			wantOK:   true,
		},
		{
			name:     "job-start",
			argv:     []string{"-C", "projects/app", "job", "start", "--", "go", "test"},
			wantSub:  "job",
			wantRest: []string{"start", "-C", "projects/app", "--", "go", "test"},
			wantOK:   true,
		},
		{
			name:     "job-list",
			argv:     []string{"-C", "projects/app", "job", "list"},
			wantSub:  "job",
			wantRest: []string{"list"},
			wantOK:   true,
		},
		{
			name:   "shell-command",
			argv:   []string{"-C", "projects/app", "git", "status"},
			wantOK: false,
		},
		{
			name:     "read_file",
			argv:     []string{"-C", "projects/app", "read_file", "main.go"},
			wantSub:  "read_file",
			wantRest: []string{"-C", "projects/app", "main.go"},
			wantOK:   true,
		},
		{
			name:     "write_file",
			argv:     []string{"--cwd", "projects/app", "write_file", "new.txt"},
			wantSub:  "write_file",
			wantRest: []string{"-C", "projects/app", "new.txt"},
			wantOK:   true,
		},
		{
			name:     "edit_file",
			argv:     []string{"-C", "projects/app", "edit_file", "main.go"},
			wantSub:  "edit_file",
			wantRest: []string{"-C", "projects/app", "main.go"},
			wantOK:   true,
		},
		{
			name:     "read_file-eq-short",
			argv:     []string{"-C=projects/app", "read_file", "main.go"},
			wantSub:  "read_file",
			wantRest: []string{"-C", "projects/app", "main.go"},
			wantOK:   true,
		},
		{
			name:     "edit_file-eq-long",
			argv:     []string{"--cwd=projects/app", "edit_file", "main.go"},
			wantSub:  "edit_file",
			wantRest: []string{"-C", "projects/app", "main.go"},
			wantOK:   true,
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			sub, rest, ok := rewriteLeadingCWDSubcommand(tc.argv)
			if ok != tc.wantOK || sub != tc.wantSub || !reflect.DeepEqual(rest, tc.wantRest) {
				t.Fatalf("got (%q, %v, %v), want (%q, %v, %v)", sub, rest, ok, tc.wantSub, tc.wantRest, tc.wantOK)
			}
		})
	}
}

func TestParsePushAndPullWithCWD(t *testing.T) {
	t.Setenv("DEVCTL_AUTO_TILDE", "0")

	pOpts, err := parsePushArgs([]string{"-C", "projects/app", "/tmp/local.txt", "sub/remote.txt"})
	if err != nil {
		t.Fatalf("parsePushArgs relative: %v", err)
	}
	if pOpts.remotePath != "projects/app/sub/remote.txt" {
		t.Fatalf("got remotePath %q, want projects/app/sub/remote.txt", pOpts.remotePath)
	}

	pAbs, err := parsePushArgs([]string{"-C", "projects/app", "/tmp/local.txt", "/tmp/remote.txt"})
	if err != nil {
		t.Fatalf("parsePushArgs abs: %v", err)
	}
	if pAbs.remotePath != "/tmp/remote.txt" {
		t.Fatalf("got abs remotePath %q, want /tmp/remote.txt", pAbs.remotePath)
	}

	remotes, localTarget, _, err := parsePullArgs([]string{"-C", "projects/app", "README.md", "~/other.md", "/tmp/out"})
	if err != nil {
		t.Fatalf("parsePullArgs: %v", err)
	}
	wantRemotes := []string{"projects/app/README.md", "~/other.md"}
	if !reflect.DeepEqual(remotes, wantRemotes) || localTarget != "/tmp/out" {
		t.Fatalf("got remotes=%v local=%q, want %v /tmp/out", remotes, localTarget, wantRemotes)
	}
}

func TestDispatchMainVersionFlag(t *testing.T) {
	for _, flag := range []string{"--version", "-V"} {
		t.Run(flag, func(t *testing.T) {
			oldOut := os.Stdout
			r, w, err := os.Pipe()
			if err != nil {
				t.Fatalf("pipe: %v", err)
			}
			os.Stdout = w
			code := dispatchMain([]string{flag})
			_ = w.Close()
			os.Stdout = oldOut
			out, _ := io.ReadAll(r)
			_ = r.Close()

			if code != 0 {
				t.Fatalf("dispatchMain(%q) exit = %d, want 0", flag, code)
			}
			got := strings.TrimSpace(string(out))
			if !strings.Contains(got, clientVersion) {
				t.Fatalf("dispatchMain(%q) stdout = %q, want substring %q", flag, got, clientVersion)
			}
		})
	}
}

func TestNormalizeLocalHomeAcrossSubcommands(t *testing.T) {
	localHome := "/tmp/local-sandbox-home"
	t.Setenv("HOME", localHome)
	t.Setenv("DEVCTL_STATE_DIR", t.TempDir())
	t.Setenv("DEVCTL_AUTO_TILDE", "1")
	saveRemoteHome("/home/remote_user")

	rOpts, err := parseReadArgs([]string{"-C", localHome + "/projects/app", localHome + "/projects/app/main.go"})
	if err != nil {
		t.Fatalf("parseReadArgs: %v", err)
	}
	if rOpts.cwd != "~/projects/app" || rOpts.targetPath != "~/projects/app/main.go" {
		t.Fatalf("read opts = (%q, %q), want (~/projects/app, ~/projects/app/main.go)", rOpts.cwd, rOpts.targetPath)
	}

	spec, err := parseTaskArgs([]string{"--", localHome + "/.local/bin/win-browser", "open", localHome + "/projects/app"}, true, true)
	if err != nil {
		t.Fatalf("parseTaskArgs: %v", err)
	}
	wantArgv := []string{"/home/remote_user/.local/bin/win-browser", "open", "/home/remote_user/projects/app"}
	if !reflect.DeepEqual(spec.Argv, wantArgv) {
		t.Fatalf("run-argv = %v, want %v", spec.Argv, wantArgv)
	}
}

func captureDispatchOutput(t *testing.T, argv []string) (int, string, string) {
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
	code := dispatchMain(argv)
	_ = outW.Close()
	_ = errW.Close()
	os.Stdout, os.Stderr = oldOut, oldErr
	outBytes, _ := io.ReadAll(outR)
	errBytes, _ := io.ReadAll(errR)
	_ = outR.Close()
	_ = errR.Close()
	return code, string(outBytes), string(errBytes)
}

func TestTopHelpCutoverAndHiddenAliases(t *testing.T) {
	code, stdout, stderr := captureDispatchOutput(t, []string{"--help"})
	if code != 0 {
		t.Fatalf("--help exit = %d, want 0 (stderr=%q)", code, stderr)
	}
	for _, want := range []string{"read_file", "write_file", "edit_file", "status", "push", "pull", "job", "--no-trunc"} {
		if !strings.Contains(stdout, want) {
			t.Fatalf("--help missing %q:\n%s", want, stdout)
		}
	}
	for _, line := range strings.Split(stdout, "\n") {
		fields := strings.Fields(line)
		if len(fields) > 0 && (fields[0] == "read" || fields[0] == "patch") {
			t.Fatalf("--help still lists legacy subcommand %q:\n%s", fields[0], stdout)
		}
	}

	for _, retired := range []string{"read", "patch"} {
		if _, ok := namedDispatchers[retired]; ok {
			t.Fatalf("retired subcommand %q should not be in namedDispatchers", retired)
		}
	}
}

func TestLikelySubcommandTypoHints(t *testing.T) {
	cases := []struct {
		argv     []string
		wantHint string
	}{
		{argv: []string{"view_file"}, wantHint: "devctl read_file"},
		{argv: []string{"view_file", "foo.go"}, wantHint: "devctl read_file"},
		{argv: []string{"read", "foo.go"}, wantHint: "devctl read_file"},
		{argv: []string{"patch", "-f", "a.patch"}, wantHint: "devctl edit_file"},
		{argv: []string{"write_to_file"}, wantHint: "devctl write_file"},
		{argv: []string{"write_to_file", "foo.go"}, wantHint: "devctl write_file"},
		{argv: []string{"replace_file_content"}, wantHint: "devctl edit_file"},
		{argv: []string{"replace_file_content", "foo.go"}, wantHint: "devctl edit_file"},
		{argv: []string{"edit"}, wantHint: "devctl edit_file"},
		{argv: []string{"edit", "foo.go"}, wantHint: "devctl edit_file"},
		{argv: []string{"write"}, wantHint: "devctl write_file"},
		{argv: []string{"write", "foo.go"}, wantHint: "devctl write_file"},
		{argv: []string{"-C", "projects/app", "view_file", "foo.go"}, wantHint: "devctl read_file"},
		{argv: []string{"-C=projects/app", "edit", "foo.go"}, wantHint: "devctl edit_file"},
	}
	for _, tc := range cases {
		t.Run(strings.Join(tc.argv, "_"), func(t *testing.T) {
			code, _, stderr := captureDispatchOutput(t, tc.argv)
			if code != 2 {
				t.Fatalf("dispatchMain(%v) exit = %d, want 2 (stderr=%q)", tc.argv, code, stderr)
			}
			trimmed := strings.TrimSpace(stderr)
			if strings.Contains(trimmed, "\n") {
				t.Fatalf("expected 1-line hint, got %q", trimmed)
			}
			if !strings.Contains(trimmed, tc.wantHint) {
				t.Fatalf("stderr = %q, want substring %q", trimmed, tc.wantHint)
			}
		})
	}
}

func TestBuildReadQueryRejectsOffsetLineConflict(t *testing.T) {
	cases := []readCLIOpts{
		{targetPath: "a.go", hasOffset: true, offset: 10, linesSpec: "1:5"},
		{targetPath: "a.go", hasOffset: true, offset: 10, startLine: 2},
		{targetPath: "a.go", hasOffset: true, offset: 10, endLine: 20},
	}
	for _, tc := range cases {
		if _, err := buildReadQuery(tc); err == nil {
			t.Fatalf("expected conflict error for %+v", tc)
		}
	}
}

func TestStatusHelpAndRoutesOutputAndTotalOutageSingleLine(t *testing.T) {
	code, out, errOut := captureDispatchOutput(t, []string{"status", "--help"})
	if code != 0 || !strings.Contains(out, "--routes") || errOut != "" {
		t.Fatalf("status --help: code=%d out=%q err=%q", code, out, errOut)
	}

	// Spin up in-process poolDaemon against two dead TCP ports to verify total outage output & status --routes.
	dead1 := closedLocalURL(t)
	dead2 := closedLocalURL(t)
	cfgFile := t.TempDir() + "/client.json"
	rawCfg := `{"base_url":"` + dead1 + `","fallback_urls":["` + dead2 + `"],"token":"tok"}`
	if err := os.WriteFile(cfgFile, []byte(rawCfg), 0o600); err != nil {
		t.Fatalf("write config: %v", err)
	}
	sdir := t.TempDir()
	t.Setenv("DEVCTL_CONFIG", cfgFile)
	t.Setenv("DEVCTL_STATE_DIR", sdir)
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

	// 1. Total outage across 2 paths emits single concise stderr line and exits 1.
	codeOutage, stdOut, stdErr := captureDispatchOutput(t, []string{"--", "echo", "hi"})
	if codeOutage != 1 {
		t.Fatalf("total outage exit code = %d, want 1 (stderr=%q)", codeOutage, stdErr)
	}
	if stdOut != "" {
		t.Fatalf("expected empty stdout on outage, got %q", stdOut)
	}
	wantLine := "devctl: unreachable across 2 paths (last: network)"
	if strings.TrimSpace(stdErr) != wantLine {
		t.Fatalf("total outage stderr = %q, want single line %q", strings.TrimSpace(stdErr), wantLine)
	}

	// 2. devctl status --routes prints route table even when health fails, and exits 1.
	codeRoutes, routesOut, routesErr := captureDispatchOutput(t, []string{"status", "--routes"})
	if codeRoutes != 1 {
		t.Fatalf("status --routes on outage exit = %d, want 1", codeRoutes)
	}
	if strings.TrimSpace(routesErr) != wantLine {
		t.Fatalf("status --routes stderr = %q, want %q", strings.TrimSpace(routesErr), wantLine)
	}
	if !strings.Contains(routesOut, dead1) || !strings.Contains(routesOut, dead2) || !strings.Contains(routesOut, "EWMA_MS") {
		t.Fatalf("expected routes table on stdout, got %q", routesOut)
	}
}
