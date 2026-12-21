package runner

import (
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"sync"
	"time"

	"devd/internal/audit"
)

const (
	// DefaultMaxOutputBytes is the default stdout cap before spilling to disk.
	DefaultMaxOutputBytes = 16 * 1024
	// DefaultHeadBytes is the leading stdout excerpt streamed before truncation.
	DefaultHeadBytes = 8 * 1024
	// DefaultTailBytes is the trailing stdout excerpt emitted after the spill hint.
	DefaultTailBytes = 4 * 1024
	// SpillMaxAge is the retention window for lazily pruned spill files.
	SpillMaxAge = 24 * time.Hour
	// SpillMaxFiles is the maximum number of spill files kept after lazy pruning.
	SpillMaxFiles = 50
)

// DefaultSpillDir returns the UID-scoped devd-managed spill directory under os.TempDir().
func DefaultSpillDir() string {
	if uid := os.Getuid(); uid >= 0 {
		return filepath.Join(os.TempDir(), fmt.Sprintf("devd-spill-%d", uid))
	}
	return filepath.Join(os.TempDir(), "devd-spill")
}

// resolveOutputCap computes (maxBytes, headBytes, tailBytes) for a run spec.
func resolveOutputCap(specMax *int) (int, int, int) {
	capBytes := DefaultMaxOutputBytes
	if specMax != nil {
		capBytes = *specMax
	}
	if capBytes <= 0 {
		return 0, 0, 0
	}
	headBytes := DefaultHeadBytes
	tailBytes := DefaultTailBytes
	if capBytes < headBytes+tailBytes {
		headBytes = (capBytes * 2) / 3
		tailBytes = capBytes - headBytes
	}
	return capBytes, headBytes, tailBytes
}

// outputCapWriter streams stdout untouched while total <= capBytes.
// Once exceeded, it keeps the head (already streamed), spills full output to disk
// with mode 0600, and emits a truncation hint plus the trailing tail on Finish.
type outputCapWriter struct {
	mu        sync.Mutex
	emit      func([]byte)
	capBytes  int
	headBytes int
	tailBytes int
	spillDir  string

	total     int64
	headCopy  []byte
	midBuf    []byte
	tailBuf   []byte
	spilled   bool
	spillFile *os.File
	spillPath string
	spillErr  string
	finished  bool
}

func newOutputCapWriter(emit func([]byte), capBytes int, spillDir string) *outputCapWriter {
	maxB, headB, tailB := resolveOutputCap(&capBytes)
	if spillDir == "" {
		spillDir = DefaultSpillDir()
	}
	return &outputCapWriter{
		emit:      emit,
		capBytes:  maxB,
		headBytes: headB,
		tailBytes: tailB,
		spillDir:  spillDir,
	}
}

func (w *outputCapWriter) Write(p []byte) (int, error) {
	if len(p) == 0 {
		return 0, nil
	}
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.capBytes <= 0 {
		w.emit(p)
		return len(p), nil
	}
	if w.spilled {
		w.appendSpilledLocked(p)
		return len(p), nil
	}
	w.appendBufferedLocked(p)
	return len(p), nil
}

func (w *outputCapWriter) appendBufferedLocked(p []byte) {
	if w.total+int64(len(p)) > int64(w.capBytes) {
		w.triggerSpillLocked(p)
		return
	}
	w.total += int64(len(p))
	remHead := w.headBytes - len(w.headCopy)
	if remHead > 0 {
		n := min(remHead, len(p))
		chunk := make([]byte, n)
		copy(chunk, p[:n])
		w.headCopy = append(w.headCopy, chunk...)
		w.emit(chunk)
		p = p[n:]
	}
	if len(p) > 0 {
		w.midBuf = append(w.midBuf, p...)
	}
}

func (w *outputCapWriter) triggerSpillLocked(p []byte) {
	// Stream any remaining head bytes before switching to spill mode.
	remHead := w.headBytes - len(w.headCopy)
	if remHead > 0 {
		n := min(remHead, len(p))
		chunk := make([]byte, n)
		copy(chunk, p[:n])
		w.headCopy = append(w.headCopy, chunk...)
		w.emit(chunk)
		w.total += int64(n)
		w.openAndWriteSpillLocked(p[n:])
		return
	}
	w.openAndWriteSpillLocked(p)
}

func (w *outputCapWriter) openAndWriteSpillLocked(p []byte) {
	w.spilled = true
	w.total += int64(len(p))
	if w.tailBytes > 0 {
		combined := make([]byte, 0, len(w.midBuf)+len(p))
		combined = append(combined, w.midBuf...)
		combined = append(combined, p...)
		w.updateTailLocked(combined)
	}
	f, path, err := createSpillFile(w.spillDir)
	if err == nil {
		if err = writeAllChunks(f, w.headCopy, w.midBuf, p); err != nil {
			_ = f.Close()
			_ = os.Remove(path)
		} else {
			w.spillFile = f
			w.spillPath = path
		}
	}
	if err != nil {
		w.spillErr = err.Error()
	}
	// Release head/mid buffers once spilled so memory stays bounded.
	w.headCopy = nil
	w.midBuf = nil
}

func writeAllChunks(f *os.File, chunks ...[]byte) error {
	for _, c := range chunks {
		if len(c) == 0 {
			continue
		}
		if _, err := f.Write(c); err != nil {
			return err
		}
	}
	return nil
}

func (w *outputCapWriter) appendSpilledLocked(p []byte) {
	w.total += int64(len(p))
	if w.spillFile != nil {
		if _, err := w.spillFile.Write(p); err != nil {
			_ = w.spillFile.Close()
			_ = os.Remove(w.spillPath)
			w.spillFile = nil
			w.spillPath = ""
		}
	}
	w.updateTailLocked(p)
}

func (w *outputCapWriter) updateTailLocked(p []byte) {
	if w.tailBytes <= 0 || len(p) == 0 {
		return
	}
	if len(p) >= w.tailBytes {
		w.tailBuf = append(w.tailBuf[:0], p[len(p)-w.tailBytes:]...)
		return
	}
	overflow := len(w.tailBuf) + len(p) - w.tailBytes
	if overflow > 0 {
		copy(w.tailBuf, w.tailBuf[overflow:])
		w.tailBuf = w.tailBuf[:len(w.tailBuf)-overflow]
	}
	w.tailBuf = append(w.tailBuf, p...)
}

// SpillStats reports whether stdout exceeded the output cap and the total stdout byte count.
func (w *outputCapWriter) SpillStats() (bool, int64) {
	w.mu.Lock()
	defer w.mu.Unlock()
	return w.spilled, w.total
}

// SpillID returns the stable short identifier derived from the spill file basename.
func (w *outputCapWriter) SpillID() string {
	w.mu.Lock()
	defer w.mu.Unlock()
	return audit.SpillIDFromPath(w.spillPath)
}

// Close idempotently releases any open spill file descriptor.
func (w *outputCapWriter) Close() {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.spillFile != nil {
		_ = w.spillFile.Close()
		w.spillFile = nil
	}
}

func (w *outputCapWriter) Finish() {
	w.mu.Lock()
	defer w.mu.Unlock()
	if w.finished || w.capBytes <= 0 {
		return
	}
	w.finished = true
	if !w.spilled {
		if len(w.midBuf) > 0 {
			w.emit(w.midBuf)
			w.midBuf = nil
		}
		w.headCopy = nil
		return
	}
	if w.spillFile != nil {
		_ = w.spillFile.Close()
		w.spillFile = nil
	}
	truncBytes := w.total - int64(w.headBytes) - int64(len(w.tailBuf))
	if truncBytes < 0 {
		truncBytes = 0
	}
	var marker string
	if w.spillPath != "" {
		marker = fmt.Sprintf("\n... [truncated %d bytes; full output saved to %s — inspect with: devctl read_file %s] ...\n",
			truncBytes, w.spillPath, w.spillPath)
	} else if w.spillErr != "" {
		marker = fmt.Sprintf("\n... [truncated %d bytes; spill unavailable: %s] ...\n", truncBytes, w.spillErr)
	} else {
		marker = fmt.Sprintf("\n... [truncated %d bytes] ...\n", truncBytes)
	}
	w.emit([]byte(marker))
	if len(w.tailBuf) > 0 {
		w.emit(w.tailBuf)
		w.tailBuf = nil
	}
}

func createSpillFile(dir string) (*os.File, string, error) {
	if err := ensureSpillDir(dir); err != nil {
		return nil, "", err
	}
	PruneSpillDir(dir, SpillMaxAge, SpillMaxFiles-1)
	f, err := os.CreateTemp(dir, "stdout-*.log")
	if err != nil {
		return nil, "", err
	}
	if err := f.Chmod(0o600); err != nil {
		name := f.Name()
		_ = f.Close()
		_ = os.Remove(name)
		return nil, "", err
	}
	return f, f.Name(), nil
}

func ensureSpillDir(dir string) error {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	info, err := os.Lstat(dir)
	if err != nil {
		return err
	}
	if !info.IsDir() || info.Mode()&os.ModeSymlink != 0 {
		return fmt.Errorf("spill dir is not a regular directory: %s", dir)
	}
	if runtime.GOOS == "windows" || info.Mode().Perm() == 0o700 {
		return nil
	}
	if err := os.Chmod(dir, 0o700); err != nil {
		return fmt.Errorf("chmod spill dir 0700: %w", err)
	}
	info, err = os.Lstat(dir)
	if err != nil {
		return err
	}
	if info.Mode().Perm() != 0o700 {
		return fmt.Errorf("spill dir mode %04o != 0700", info.Mode().Perm())
	}
	return nil
}

type spillEntry struct {
	path    string
	name    string
	modTime time.Time
}

// PruneSpillDir removes spill files older than maxAge and caps retained files at maxFiles.
func PruneSpillDir(dir string, maxAge time.Duration, maxFiles int) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		return
	}
	cutoff := time.Now().Add(-maxAge)
	var kept []spillEntry
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasPrefix(entry.Name(), "stdout-") {
			continue
		}
		full := filepath.Join(dir, entry.Name())
		info, err := entry.Info()
		if err != nil {
			continue
		}
		if info.ModTime().Before(cutoff) {
			_ = os.Remove(full)
			continue
		}
		kept = append(kept, spillEntry{path: full, name: entry.Name(), modTime: info.ModTime()})
	}
	if maxFiles < 0 || len(kept) <= maxFiles {
		return
	}
	slices.SortFunc(kept, func(a, b spillEntry) int {
		if !a.modTime.Equal(b.modTime) {
			if a.modTime.After(b.modTime) {
				return -1
			}
			return 1
		}
		return strings.Compare(b.name, a.name)
	})
	for _, stale := range kept[maxFiles:] {
		_ = os.Remove(stale.path)
	}
}
