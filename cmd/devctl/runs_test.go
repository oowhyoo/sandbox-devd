package main

import (
	"reflect"
	"testing"
)

func TestParseTaskOutputCapFlags(t *testing.T) {
	specNoTrunc, err := parseTaskArgs([]string{"--no-trunc", "--", "echo", "hi"}, true, true)
	if err != nil {
		t.Fatalf("parseTaskArgs --no-trunc: %v", err)
	}
	if specNoTrunc.MaxOutputBytes == nil || *specNoTrunc.MaxOutputBytes != 0 {
		t.Fatalf("want MaxOutputBytes=0, got %v", specNoTrunc.MaxOutputBytes)
	}

	specCustom, err := parseTaskArgs([]string{"--max-output", "4096", "--", "echo", "hi"}, true, true)
	if err != nil {
		t.Fatalf("parseTaskArgs --max-output: %v", err)
	}
	if specCustom.MaxOutputBytes == nil || *specCustom.MaxOutputBytes != 4096 {
		t.Fatalf("want MaxOutputBytes=4096, got %v", specCustom.MaxOutputBytes)
	}

	if _, err := parseTaskArgs([]string{"--max-output", "-5", "--", "echo", "hi"}, true, true); err == nil {
		t.Fatalf("expected error for negative --max-output")
	}
	if _, err := parseTaskArgs([]string{"--max-output", "abc", "--", "echo", "hi"}, true, true); err == nil {
		t.Fatalf("expected error for non-numeric --max-output")
	}
}

func TestAutoArgvDispatchClassification(t *testing.T) {
	t.Setenv("DEVCTL_AUTO_TILDE", "0")

	argvCases := []struct {
		name string
		args []string
		want []string
	}{
		{"git status", []string{"git", "status"}, []string{"git", "status"}},
		{"single bare prog", []string{"ls"}, []string{"ls"}},
		{"with flags", []string{"-C", "sub", "go", "test", "./..."}, []string{"go", "test", "./..."}},
		{"no-trunc bare", []string{"--no-trunc", "cat", "file.txt"}, []string{"cat", "file.txt"}},
	}
	for _, tc := range argvCases {
		t.Run("argv/"+tc.name, func(t *testing.T) {
			spec, err := parseTaskArgs(tc.args, true, true)
			if err != nil {
				t.Fatalf("parseTaskArgs(%v): %v", tc.args, err)
			}
			if !reflect.DeepEqual(spec.Argv, tc.want) || spec.Shell != "" {
				t.Fatalf("got argv=%v shell=%q, want argv=%v shell=\"\"", spec.Argv, spec.Shell, tc.want)
			}
		})
	}

	shellCases := []struct {
		name string
		args []string
	}{
		{"single quoted shell", []string{"printf 'shell-arg-ok'"}},
		{"pipe", []string{"echo", "a", "|", "cat"}},
		{"and-and", []string{"true", "&&", "echo", "ok"}},
		{"or-or", []string{"false", "||", "echo", "ok"}},
		{"semicolon", []string{"echo", "a;", "echo", "b"}},
		{"redirect-out", []string{"echo", "a", ">", "out"}},
		{"redirect-in", []string{"cat", "<", "in"}},
		{"dollar", []string{"echo", "$HOME"}},
		{"backtick", []string{"echo", "`id`"}},
		{"tilde", []string{"ls", "~/.config"}},
		{"glob-star", []string{"ls", "*.go"}},
		{"glob-qmark", []string{"ls", "?.go"}},
		{"newline", []string{"echo", "a\nb"}},
		{"env-assign", []string{"FOO=bar", "env"}},
		{"brace-expand", []string{"echo", "{a,b}"}},
		{"comment", []string{"echo", "hi", "#note"}},
	}
	for _, tc := range shellCases {
		t.Run("shell/"+tc.name, func(t *testing.T) {
			spec, err := parseTaskArgs(tc.args, true, true)
			if err != nil {
				t.Fatalf("parseTaskArgs(%v): %v", tc.args, err)
			}
			if len(spec.Argv) != 0 || spec.Shell == "" {
				t.Fatalf("got argv=%v shell=%q, want run-shell", spec.Argv, spec.Shell)
			}
		})
	}
}
