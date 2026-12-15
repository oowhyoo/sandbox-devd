package main

import (
	"io"
	"os"
	"reflect"
	"strings"
	"testing"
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
			name:     "patch",
			argv:     []string{"-C", "projects/app", "patch", "-f", "/tmp/a.patch"},
			wantSub:  "patch",
			wantRest: []string{"-C", "projects/app", "-f", "/tmp/a.patch"},
			wantOK:   true,
		},
		{
			name:     "read",
			argv:     []string{"--cwd", "projects/app", "read", "README.md"},
			wantSub:  "read",
			wantRest: []string{"-C", "projects/app", "README.md"},
			wantOK:   true,
		},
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

	pOpts, err := parsePatchArgs([]string{"-C", localHome + "/projects/app", "-f", localHome + "/local.patch"})
	if err != nil {
		t.Fatalf("parsePatchArgs: %v", err)
	}
	if pOpts.cwd != "~/projects/app" {
		t.Fatalf("patch cwd = %q, want %q", pOpts.cwd, "~/projects/app")
	}
	if pOpts.filePath != localHome+"/local.patch" {
		t.Fatalf("patch local filePath was unexpectedly rewritten: %q", pOpts.filePath)
	}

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
