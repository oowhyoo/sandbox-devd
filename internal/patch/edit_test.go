package patch

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

func TestEditFileSingleAndMultiBlock(t *testing.T) {
	guard, dir := newTestGuard(t)
	locker := NewPerPathLocker()
	target := filepath.Join(dir, "app.go")
	orig := "package main\n\nfunc a() int { return 1 }\nfunc b() int { return 2 }\n"
	if err := os.WriteFile(target, []byte(orig), 0o644); err != nil {
		t.Fatal(err)
	}

	// Dry-run returns diff without mutating file.
	res, err := EditFile(guard, locker, EditOptions{
		CWD:  dir,
		Path: "app.go",
		Edits: []EditBlock{
			{Target: "func a() int { return 1 }", Replacement: "func a() int { return 10 }"},
			{Target: "func b() int { return 2 }", Replacement: "func b() int { return 20 }"},
		},
		DryRun: true,
	})
	if err != nil {
		t.Fatalf("dry-run failed: %v", err)
	}
	if res.Applied != 2 || !strings.Contains(res.Diff, "-func a() int { return 1 }") || !strings.Contains(res.Diff, "+func b() int { return 20 }") {
		t.Fatalf("unexpected dry-run result: %+v", res)
	}
	afterDry, _ := os.ReadFile(target)
	if string(afterDry) != orig {
		t.Fatalf("dry-run mutated file: %q", string(afterDry))
	}

	// Live apply commits both blocks atomically.
	res, err = EditFile(guard, locker, EditOptions{
		CWD:  dir,
		Path: "app.go",
		Edits: []EditBlock{
			{Target: "func a() int { return 1 }", Replacement: "func a() int { return 10 }"},
			{Target: "func b() int { return 2 }", Replacement: "func b() int { return 20 }"},
		},
	})
	if err != nil {
		t.Fatalf("apply failed: %v", err)
	}
	if res.Applied != 2 {
		t.Fatalf("expected 2 applied edits, got %d", res.Applied)
	}
	after, _ := os.ReadFile(target)
	want := "package main\n\nfunc a() int { return 10 }\nfunc b() int { return 20 }\n"
	if string(after) != want {
		t.Fatalf("got:\n%s\nwant:\n%s", after, want)
	}
}

func TestEditFilePreservesBOMAndCRLF(t *testing.T) {
	guard, dir := newTestGuard(t)
	locker := NewPerPathLocker()
	target := filepath.Join(dir, "win.txt")
	orig := utf8BOM + "alpha\r\nbeta\r\ngamma\r\n"
	if err := os.WriteFile(target, []byte(orig), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := EditFile(guard, locker, EditOptions{
		CWD:   dir,
		Path:  "win.txt",
		Edits: []EditBlock{{Target: "beta", Replacement: "BETA"}},
	}); err != nil {
		t.Fatalf("edit failed: %v", err)
	}
	got, _ := os.ReadFile(target)
	want := utf8BOM + "alpha\r\nBETA\r\ngamma\r\n"
	if string(got) != want {
		t.Fatalf("got %q, want %q", string(got), want)
	}
}

func TestEditFile4PassToleranceAndStrictUniqueness(t *testing.T) {
	guard, dir := newTestGuard(t)
	locker := NewPerPathLocker()
	target := filepath.Join(dir, "fuzz.txt")
	// Contains Unicode em-dash and curly quotes (pass 4) and indented lines (pass 3).
	orig := "header\n    say \u201chello\u201d \u2014 world\nfooter\n"
	if err := os.WriteFile(target, []byte(orig), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := EditFile(guard, locker, EditOptions{
		CWD:   dir,
		Path:  "fuzz.txt",
		Edits: []EditBlock{{Target: `say "hello" - world`, Replacement: `    say "hi" - world`}},
	}); err != nil {
		t.Fatalf("pass-4 unique edit failed: %v", err)
	}
	got, _ := os.ReadFile(target)
	if !strings.Contains(string(got), `say "hi" - world`) {
		t.Fatalf("expected replaced line, got %q", string(got))
	}

	// Ambiguous multi-match without AllowAll returns ErrKindConflict listing line numbers.
	dupPath := filepath.Join(dir, "dup.txt")
	dupOrig := "keep\ntarget line\nmid\ntarget line\nend\n"
	if err := os.WriteFile(dupPath, []byte(dupOrig), 0o644); err != nil {
		t.Fatal(err)
	}
	_, err := EditFile(guard, locker, EditOptions{
		CWD:  dir,
		Path: "dup.txt",
		Edits: []EditBlock{
			{Target: "keep", Replacement: "KEEP"},
			{Target: "target line", Replacement: "CHANGED"},
		},
	})
	var ae *ApplyError
	if !errors.As(err, &ae) || ae.Kind != ErrKindConflict {
		t.Fatalf("expected ErrKindConflict, got %v", err)
	}
	if !strings.Contains(ae.Error(), "2") || !strings.Contains(ae.Error(), "4") {
		t.Fatalf("expected matched line numbers 2 and 4 in error: %v", ae)
	}
	afterDup, _ := os.ReadFile(dupPath)
	if string(afterDup) != dupOrig {
		t.Fatalf("ambiguous edit mutated file: %q", string(afterDup))
	}

	// With AllowAll: true, all matches are replaced.
	res, err := EditFile(guard, locker, EditOptions{
		CWD:   dir,
		Path:  "dup.txt",
		Edits: []EditBlock{{Target: "target line", Replacement: "CHANGED", AllowAll: true}},
	})
	if err != nil {
		t.Fatalf("allow_all edit failed: %v", err)
	}
	if res.Applied != 2 {
		t.Fatalf("expected 2 applied replacements, got %d", res.Applied)
	}
	afterAll, _ := os.ReadFile(dupPath)
	if strings.Count(string(afterAll), "CHANGED") != 2 {
		t.Fatalf("expected 2 CHANGED lines, got %q", string(afterAll))
	}
}

func TestEditFileMismatchNearestContextAndAtomicity(t *testing.T) {
	guard, dir := newTestGuard(t)
	locker := NewPerPathLocker()
	target := filepath.Join(dir, "long.txt")
	var b strings.Builder
	for i := 1; i <= 40; i++ {
		fmt.Fprintf(&b, "line %02d payload\n", i)
	}
	orig := b.String()
	if err := os.WriteFile(target, []byte(orig), 0o644); err != nil {
		t.Fatal(err)
	}

	_, err := EditFile(guard, locker, EditOptions{
		CWD:  dir,
		Path: "long.txt",
		Edits: []EditBlock{
			{Target: "line 01 payload", Replacement: "SHOULD_NOT_APPLY"},
			{Target: "line 25 WRONG_TOKEN", Replacement: "NOPE"},
		},
	})
	var ae *ApplyError
	if !errors.As(err, &ae) || ae.Kind != ErrKindMatch {
		t.Fatalf("expected ErrKindMatch, got %v", err)
	}
	var mm *EditMismatchError
	if !errors.As(ae.Err, &mm) {
		t.Fatalf("expected *EditMismatchError, got %T: %v", ae.Err, ae.Err)
	}
	if mm.NearestStartLine < 1 || !strings.Contains(mm.NearestSnippet, "25: line 25 payload") {
		t.Fatalf("expected nearest snippet around line 25, got start=%d snippet:\n%s", mm.NearestStartLine, mm.NearestSnippet)
	}
	after, _ := os.ReadFile(target)
	if string(after) != orig {
		t.Fatalf("mismatch mutated file!")
	}
}

func TestEditFileValidationAndEmptyTarget(t *testing.T) {
	guard, dir := newTestGuard(t)
	locker := NewPerPathLocker()
	p := filepath.Join(dir, "x.txt")
	_ = os.WriteFile(p, []byte("hello\n"), 0o644)

	cases := []EditOptions{
		{CWD: dir, Path: "", Edits: []EditBlock{{Target: "a", Replacement: "b"}}},
		{CWD: dir, Path: "x.txt", Edits: nil},
		{CWD: dir, Path: "x.txt", Edits: []EditBlock{{Target: "", Replacement: "b"}}},
	}
	for i, tc := range cases {
		_, err := EditFile(guard, locker, tc)
		var ae *ApplyError
		if !errors.As(err, &ae) || ae.Kind != ErrKindParse {
			t.Fatalf("case %d: expected ErrKindParse, got %v", i, err)
		}
	}
}

func TestEditFileConcurrentSamePath(t *testing.T) {
	guard, dir := newTestGuard(t)
	locker := NewPerPathLocker()
	p := filepath.Join(dir, "conc.txt")
	var b strings.Builder
	for i := 0; i < 12; i++ {
		fmt.Fprintf(&b, "slot_%02d=old\n", i)
	}
	if err := os.WriteFile(p, []byte(b.String()), 0o644); err != nil {
		t.Fatal(err)
	}

	var wg sync.WaitGroup
	errs := make(chan error, 12)
	for i := 0; i < 12; i++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			_, err := EditFile(guard, locker, EditOptions{
				CWD:  dir,
				Path: "conc.txt",
				Edits: []EditBlock{{
					Target:      fmt.Sprintf("slot_%02d=old", id),
					Replacement: fmt.Sprintf("slot_%02d=new", id),
				}},
			})
			if err != nil {
				errs <- err
			}
		}(i)
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Fatalf("concurrent edit failed: %v", err)
	}
	got, _ := os.ReadFile(p)
	for i := 0; i < 12; i++ {
		want := fmt.Sprintf("slot_%02d=new", i)
		if !strings.Contains(string(got), want) {
			t.Fatalf("missing %s after concurrent edits:\n%s", want, got)
		}
	}
}
