package runner

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"
)

func TestOutputCapUnderLimitStreamsWithoutSpill(t *testing.T) {
	dir := t.TempDir()
	var got bytes.Buffer
	capW := newOutputCapWriter(func(p []byte) { got.Write(p) }, DefaultMaxOutputBytes, dir)

	payload := bytes.Repeat([]byte("a"), DefaultMaxOutputBytes)
	capW.Write(payload[:1000])
	capW.Write(payload[1000:])
	capW.Finish()

	if !bytes.Equal(got.Bytes(), payload) {
		t.Fatalf("got %d bytes, want %d exact bytes", got.Len(), len(payload))
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatalf("readdir: %v", err)
	}
	if len(entries) != 0 {
		t.Fatalf("expected 0 spill files, got %d", len(entries))
	}
}

func TestOutputCapOverLimitSpillsAndEmitsHeadTail(t *testing.T) {
	dir := t.TempDir()
	var got bytes.Buffer
	capW := newOutputCapWriter(func(p []byte) { got.Write(p) }, DefaultMaxOutputBytes, dir)

	var full bytes.Buffer
	for i := 0; i < 600; i++ {
		fmt.Fprintf(&full, "line-%04d-%s\n", i, strings.Repeat("x", 40))
	}
	data := full.Bytes()
	// Write in varied chunks to exercise head, middle, and tail boundaries.
	for off := 0; off < len(data); off += 3000 {
		end := min(off+3000, len(data))
		capW.Write(data[off:end])
	}
	capW.Finish()

	out := got.String()
	wantHead := string(data[:DefaultHeadBytes])
	wantTail := string(data[len(data)-DefaultTailBytes:])
	if !strings.HasPrefix(out, wantHead) {
		t.Fatalf("output does not start with expected %d-byte head", DefaultHeadBytes)
	}
	if !strings.HasSuffix(out, wantTail) {
		t.Fatalf("output does not end with expected %d-byte tail", DefaultTailBytes)
	}
	re := regexp.MustCompile(`devctl read_file ([^\s\]]+)`)
	m := re.FindStringSubmatch(out)
	if len(m) != 2 {
		t.Fatalf("missing read_file spill hint in output: %q", out[DefaultHeadBytes:min(len(out), DefaultHeadBytes+300)])
	}
	spillPath := m[1]
	info, err := os.Stat(spillPath)
	if err != nil {
		t.Fatalf("stat spill file %s: %v", spillPath, err)
	}
	if info.Mode().Perm() != 0o600 {
		t.Fatalf("spill file perm = %o, want 0600", info.Mode().Perm())
	}
	spilled, err := os.ReadFile(spillPath)
	if err != nil {
		t.Fatalf("read spill file: %v", err)
	}
	if !bytes.Equal(spilled, data) {
		t.Fatalf("spill file content len=%d != original len=%d", len(spilled), len(data))
	}
}

func TestOutputCapDisabledStreamsAll(t *testing.T) {
	dir := t.TempDir()
	var got bytes.Buffer
	capW := newOutputCapWriter(func(p []byte) { got.Write(p) }, 0, dir)

	payload := bytes.Repeat([]byte("Z"), 40*1024)
	capW.Write(payload)
	capW.Finish()

	if !bytes.Equal(got.Bytes(), payload) {
		t.Fatalf("disabled cap got %d bytes, want %d", got.Len(), len(payload))
	}
	entries, _ := os.ReadDir(dir)
	if len(entries) != 0 {
		t.Fatalf("expected 0 spill files when disabled, got %d", len(entries))
	}
}

func TestPruneSpillDirAgeAndCount(t *testing.T) {
	dir := t.TempDir()
	now := time.Now()

	// Create 1 stale file > 24h old.
	stale := filepath.Join(dir, "stdout-stale.log")
	_ = os.WriteFile(stale, []byte("old"), 0o600)
	_ = os.Chtimes(stale, now.Add(-25*time.Hour), now.Add(-25*time.Hour))

	// Create 55 fresh files with ascending mtimes.
	for i := 0; i < 55; i++ {
		p := filepath.Join(dir, fmt.Sprintf("stdout-%02d.log", i))
		_ = os.WriteFile(p, []byte("fresh"), 0o600)
		ts := now.Add(time.Duration(i-60) * time.Minute)
		_ = os.Chtimes(p, ts, ts)
	}

	PruneSpillDir(dir, SpillMaxAge, SpillMaxFiles)

	if _, err := os.Stat(stale); !os.IsNotExist(err) {
		t.Fatalf("expected stale file to be pruned")
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		t.Fatalf("readdir: %v", err)
	}
	if len(entries) != SpillMaxFiles {
		t.Fatalf("expected %d remaining files, got %d", SpillMaxFiles, len(entries))
	}
	// Oldest fresh files (00..04) should be removed; newest (54) must remain.
	if _, err := os.Stat(filepath.Join(dir, "stdout-00.log")); !os.IsNotExist(err) {
		t.Fatalf("expected oldest file stdout-00.log to be pruned")
	}
	if _, err := os.Stat(filepath.Join(dir, "stdout-54.log")); err != nil {
		t.Fatalf("expected newest file stdout-54.log to remain: %v", err)
	}
}

func TestEnsureSpillDirTightensModeAndRejectsSymlink(t *testing.T) {
	base := t.TempDir()
	loose := filepath.Join(base, "loose-spill")
	if err := os.Mkdir(loose, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := ensureSpillDir(loose); err != nil {
		t.Fatalf("ensureSpillDir loose failed: %v", err)
	}
	info, err := os.Lstat(loose)
	if err != nil {
		t.Fatal(err)
	}
	if info.Mode().Perm() != 0o700 {
		t.Fatalf("expected mode 0700, got %04o", info.Mode().Perm())
	}

	target := filepath.Join(base, "real")
	if err := os.Mkdir(target, 0o700); err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(base, "sym-spill")
	if err := os.Symlink(target, link); err != nil {
		t.Fatal(err)
	}
	if err := ensureSpillDir(link); err == nil {
		t.Fatalf("expected symlink spill dir to be rejected")
	}
}

func TestOutputCapWriterSpillFailureMarker(t *testing.T) {
	var emitted strings.Builder
	badDir := filepath.Join(t.TempDir(), "file-not-dir")
	if err := os.WriteFile(badDir, []byte("x"), 0o600); err != nil {
		t.Fatal(err)
	}
	w := newOutputCapWriter(func(b []byte) { emitted.Write(b) }, 64, badDir)
	_, _ = w.Write([]byte(strings.Repeat("Z", 128)))
	w.Finish()
	w.Close()
	out := emitted.String()
	if !strings.Contains(out, "spill unavailable:") {
		t.Fatalf("expected explicit spill unavailable marker, got %q", out)
	}
}
