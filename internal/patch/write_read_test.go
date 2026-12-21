package patch

import (
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"devd/internal/pathguard"
)

func newTestGuard(t *testing.T) (*pathguard.Guard, string) {
	t.Helper()
	dir := t.TempDir()
	guard, err := pathguard.New(dir, []string{dir})
	if err != nil {
		t.Fatalf("pathguard.New: %v", err)
	}
	return guard, dir
}

func TestWriteFilePermissionDeniedReturnsForbidden(t *testing.T) {
	if runtime.GOOS == "windows" || os.Geteuid() == 0 {
		t.Skip("requires non-root Unix permission semantics")
	}
	guard, dir := newTestGuard(t)
	locker := NewPerPathLocker()
	roDir := filepath.Join(dir, "ro")
	if err := os.MkdirAll(roDir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(roDir, 0o555); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chmod(roDir, 0o755) })

	_, err := WriteFile(guard, locker, WriteOptions{
		CWD:     dir,
		Path:    "ro/blocked.txt",
		Content: "hello\n",
	})
	var ae *ApplyError
	if err == nil || !errorsAsApply(err, &ae) || ae.Kind != ErrKindForbidden {
		t.Fatalf("expected ErrKindForbidden for permission denied, got %v", err)
	}
}

func TestWriteFileCreateOverwriteAppendAndConflicts(t *testing.T) {
	guard, dir := newTestGuard(t)
	locker := NewPerPathLocker()

	// 1. Create with missing parent directories
	res, err := WriteFile(guard, locker, WriteOptions{
		CWD:     dir,
		Path:    "nested/sub/hello.txt",
		Content: "line1\nline2\n",
	})
	if err != nil {
		t.Fatalf("create failed: %v", err)
	}
	if res.Mode != "created" || res.Bytes != len("line1\nline2\n") || res.Lines != 2 {
		t.Fatalf("unexpected create result: %+v", res)
	}

	// 2. Reject existing file without --overwrite or --append (409)
	_, err = WriteFile(guard, locker, WriteOptions{
		CWD:     dir,
		Path:    "nested/sub/hello.txt",
		Content: "clobber\n",
	})
	var ae *ApplyError
	if err == nil || !errorsAsApply(err, &ae) || ae.Kind != ErrKindConflict {
		t.Fatalf("expected ErrKindConflict, got %v", err)
	}
	raw, _ := os.ReadFile(filepath.Join(dir, "nested/sub/hello.txt"))
	if string(raw) != "line1\nline2\n" {
		t.Fatalf("conflict mutated file: %q", string(raw))
	}

	// 3. Reject overwrite + append together (400)
	_, err = WriteFile(guard, locker, WriteOptions{
		CWD:       dir,
		Path:      "nested/sub/hello.txt",
		Content:   "bad",
		Overwrite: true,
		Append:    true,
	})
	if err == nil || !errorsAsApply(err, &ae) || ae.Kind != ErrKindParse {
		t.Fatalf("expected ErrKindParse for overwrite+append, got %v", err)
	}

	// 4. Append
	res, err = WriteFile(guard, locker, WriteOptions{
		CWD:     dir,
		Path:    "nested/sub/hello.txt",
		Content: "line3\n",
		Append:  true,
	})
	if err != nil {
		t.Fatalf("append failed: %v", err)
	}
	if res.Mode != "appended" {
		t.Fatalf("expected mode=appended, got %+v", res)
	}
	raw, _ = os.ReadFile(filepath.Join(dir, "nested/sub/hello.txt"))
	if string(raw) != "line1\nline2\nline3\n" {
		t.Fatalf("unexpected content after append: %q", string(raw))
	}

	// 5. Overwrite
	res, err = WriteFile(guard, locker, WriteOptions{
		CWD:       dir,
		Path:      "nested/sub/hello.txt",
		Content:   "fresh\n",
		Overwrite: true,
	})
	if err != nil {
		t.Fatalf("overwrite failed: %v", err)
	}
	if res.Mode != "overwritten" || res.Bytes != 6 || res.Lines != 1 {
		t.Fatalf("unexpected overwrite result: %+v", res)
	}
	raw, _ = os.ReadFile(filepath.Join(dir, "nested/sub/hello.txt"))
	if string(raw) != "fresh\n" {
		t.Fatalf("unexpected content after overwrite: %q", string(raw))
	}
}

func TestPerPathLockerSerializationAndParallelism(t *testing.T) {
	guard, dir := newTestGuard(t)
	locker := NewPerPathLocker()

	// Verify distinct paths do not block each other
	unlockA := locker.Lock(filepath.Join(dir, "a.txt"))
	doneB := make(chan struct{})
	go func() {
		unlockB := locker.Lock(filepath.Join(dir, "b.txt"))
		unlockB()
		close(doneB)
	}()
	select {
	case <-doneB:
	case <-time.After(2 * time.Second):
		unlockA()
		t.Fatal("distinct path lock blocked on another path")
	}
	unlockA()

	// Concurrent appends to the same file must serialize with zero lost updates
	const workers = 20
	var wg sync.WaitGroup
	errs := make(chan error, workers)
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			_, err := WriteFile(guard, locker, WriteOptions{
				CWD:     dir,
				Path:    "shared.log",
				Content: fmt.Sprintf("entry-%02d\n", id),
				Append:  true,
			})
			if err != nil {
				errs <- err
			}
		}(i)
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		t.Fatalf("concurrent write error: %v", err)
	}

	raw, err := os.ReadFile(filepath.Join(dir, "shared.log"))
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSuffix(string(raw), "\n"), "\n")
	if len(lines) != workers {
		t.Fatalf("expected %d lines, got %d:\n%s", workers, len(lines), string(raw))
	}
	locker.mu.Lock()
	remaining := len(locker.entries)
	locker.mu.Unlock()
	if remaining != 0 {
		t.Fatalf("expected lock map cleaned up, got %d entries", remaining)
	}
}

func TestReadSliceByteOffsetAnd46KiBCap(t *testing.T) {
	guard, dir := newTestGuard(t)

	// Build a file > 46 KiB
	var b strings.Builder
	for i := 1; i <= 1200; i++ {
		fmt.Fprintf(&b, "row-%04d %s\n", i, strings.Repeat("x", 45))
	}
	bigPath := filepath.Join(dir, "big.txt")
	if err := os.WriteFile(bigPath, []byte(b.String()), 0o644); err != nil {
		t.Fatal(err)
	}

	res1, err := ReadSlice(guard, ReadOptions{CWD: dir, Path: "big.txt", Start: 1, End: 800, Numbered: true})
	if err != nil {
		t.Fatalf("first read failed: %v", err)
	}
	if !res1.Truncated || res1.NextOffset <= 0 {
		t.Fatalf("expected byte truncation with NextOffset, got Truncated=%v NextOffset=%d End=%d", res1.Truncated, res1.NextOffset, res1.End)
	}
	if len(res1.Content) > maxReadBytes {
		t.Fatalf("content exceeded 46 KiB cap: %d > %d", len(res1.Content), maxReadBytes)
	}

	res2, err := ReadSlice(guard, ReadOptions{CWD: dir, Path: "big.txt", Offset: res1.NextOffset, Numbered: true})
	if err != nil {
		t.Fatalf("continuation read failed: %v", err)
	}
	if res2.Start != res1.End+1 {
		t.Fatalf("expected continuation at line %d, got line %d", res1.End+1, res2.Start)
	}

	// Offset past EOF should report cleanly without error
	eofRes, err := ReadSlice(guard, ReadOptions{CWD: dir, Path: "big.txt", Offset: int64(b.Len()) + 100, Numbered: true})
	if err != nil {
		t.Fatalf("eof offset read failed: %v", err)
	}
	if eofRes.Content != "" || eofRes.Truncated {
		t.Fatalf("expected empty non-truncated EOF result, got %+v", eofRes)
	}

	// Negative offset rejected
	if _, err := ReadSlice(guard, ReadOptions{CWD: dir, Path: "big.txt", Offset: -5, Numbered: true}); err == nil {
		t.Fatal("expected error for negative offset")
	}
}

func TestReadSliceCRLFByteOffsetContinuation(t *testing.T) {
	guard, dir := newTestGuard(t)
	var b strings.Builder
	for i := 1; i <= 2500; i++ {
		fmt.Fprintf(&b, "crlf-%04d %s\r\n", i, strings.Repeat("y", 45))
	}
	full := b.String()
	if err := os.WriteFile(filepath.Join(dir, "big_crlf.txt"), []byte(full), 0o644); err != nil {
		t.Fatal(err)
	}

	res1, err := ReadSlice(guard, ReadOptions{CWD: dir, Path: "big_crlf.txt", Start: 1, End: 800, Numbered: true})
	if err != nil {
		t.Fatalf("first CRLF read failed: %v", err)
	}
	if !res1.Truncated || res1.NextOffset <= 0 {
		t.Fatalf("expected truncated CRLF read1 with NextOffset, got %+v", res1)
	}

	res2, err := ReadSlice(guard, ReadOptions{CWD: dir, Path: "big_crlf.txt", Offset: res1.NextOffset, Numbered: true})
	if err != nil {
		t.Fatalf("second CRLF read failed: %v", err)
	}
	if res2.Start != res1.End+1 || !res2.Truncated || res2.NextOffset <= res1.NextOffset {
		t.Fatalf("unexpected CRLF read2: start=%d want=%d trunc=%v nextOffset=%d prev=%d",
			res2.Start, res1.End+1, res2.Truncated, res2.NextOffset, res1.NextOffset)
	}

	// Third read from res2.NextOffset must land cleanly on the next line (not drift backward into CRLF \n).
	res3, err := ReadSlice(guard, ReadOptions{CWD: dir, Path: "big_crlf.txt", Offset: res2.NextOffset, Numbered: true})
	if err != nil {
		t.Fatalf("third CRLF read failed: %v", err)
	}
	if res3.Start != res2.End+1 {
		t.Fatalf("CRLF offset drifted: read3 start=%d, want %d (read2.NextOffset=%d, byte=%q)",
			res3.Start, res2.End+1, res2.NextOffset, full[res2.NextOffset])
	}
	wantPrefix := fmt.Sprintf("%d: crlf-%04d ", res3.Start, res3.Start)
	if !strings.HasPrefix(res3.Content, wantPrefix) {
		t.Fatalf("read3 content prefix mismatch: got %q, want prefix %q", res3.Content[:min(len(res3.Content), 32)], wantPrefix)
	}
}

func TestReadSliceOversizedSingleLineAdvances(t *testing.T) {
	guard, dir := newTestGuard(t)
	huge := strings.Repeat("a", maxReadBytes+1024)
	full := huge + "\nsecond-line\n"
	if err := os.WriteFile(filepath.Join(dir, "huge_line.txt"), []byte(full), 0o644); err != nil {
		t.Fatal(err)
	}

	res1, err := ReadSlice(guard, ReadOptions{CWD: dir, Path: "huge_line.txt", Start: 1, End: 10, Numbered: true})
	if err != nil {
		t.Fatalf("first read failed: %v", err)
	}
	if res1.End != 1 || res1.NextOffset <= 0 || !strings.Contains(res1.Content, "1: ") {
		t.Fatalf("expected oversized first line to advance cleanly, got end=%d nextOffset=%d len=%d",
			res1.End, res1.NextOffset, len(res1.Content))
	}

	res2, err := ReadSlice(guard, ReadOptions{CWD: dir, Path: "huge_line.txt", Offset: res1.NextOffset, Numbered: true})
	if err != nil {
		t.Fatalf("second read failed: %v", err)
	}
	if res2.Start != 2 || !strings.Contains(res2.Content, "2: second-line") {
		t.Fatalf("expected line 2 after oversized line, got start=%d content=%q", res2.Start, res2.Content)
	}
}

func errorsAsApply(err error, target **ApplyError) bool {
	ae, ok := err.(*ApplyError)
	if !ok {
		return false
	}
	*target = ae
	return true
}
