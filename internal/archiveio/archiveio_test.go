package archiveio

import (
	"archive/tar"
	"bytes"
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

type errReader struct {
	err error
}

func (e errReader) Read([]byte) (int, error) {
	return 0, e.err
}

func buildTarGz(t *testing.T, writeFn func(tw *tar.Writer)) []byte {
	t.Helper()
	var buf bytes.Buffer
	gz := gzip.NewWriter(&buf)
	tw := tar.NewWriter(gz)
	writeFn(tw)
	if err := tw.Close(); err != nil {
		t.Fatalf("close tar writer: %v", err)
	}
	if err := gz.Close(); err != nil {
		t.Fatalf("close gzip writer: %v", err)
	}
	return buf.Bytes()
}

func sha256Hex(b []byte) string {
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}

func TestShouldCompressExt(t *testing.T) {
	cases := []struct {
		path string
		want bool
	}{
		{"README.md", true},
		{"main.go", true},
		{"data.json", true},
		{"Makefile", true},
		{"archive.tar", true},
		{"bundle.gz", false},
		{"bundle.TGZ", false},
		{"archive.zip", false},
		{"image.png", false},
		{"photo.JPEG", false},
		{"video.mp4", false},
		{"doc.pdf", false},
		{"font.woff2", false},
		{"dir/sub/file.zst", false},
		{"dir/sub/file.bz2", false},
		{"dir/sub/file.xz", false},
		{"dir/sub/file.7z", false},
		{"dir/sub/file.br", false},
		{"dir/sub/file.webp", false},
		{"dir/sub/file.gif", false},
		{"dir/sub/file.mkv", false},
		{"dir/sub/file.mp3", false},
		{"dir/sub/file.flac", false},
	}
	for _, tc := range cases {
		if got := ShouldCompressExt(tc.path); got != tc.want {
			t.Errorf("ShouldCompressExt(%q) = %v, want %v", tc.path, got, tc.want)
		}
	}
}

func TestWriteAtomicVerified(t *testing.T) {
	t.Run("normal write with checksum and perm", func(t *testing.T) {
		dir := t.TempDir()
		target := filepath.Join(dir, "out.bin")
		payload := []byte("hello archiveio")
		wantSHA := sha256Hex(payload)

		n, gotSHA, err := WriteAtomicVerified(bytes.NewReader(payload), WriteAtomicOpts{
			TargetPath:  target,
			Perm:        0o640,
			ExpectedSHA: strings.ToUpper(wantSHA),
			MaxBytes:    int64(len(payload)),
			TempPrefix:  ".custom-*",
		})
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if n != int64(len(payload)) {
			t.Fatalf("written = %d, want %d", n, len(payload))
		}
		if gotSHA != wantSHA {
			t.Fatalf("sha = %q, want %q", gotSHA, wantSHA)
		}
		data, err := os.ReadFile(target)
		if err != nil {
			t.Fatalf("read target: %v", err)
		}
		if !bytes.Equal(data, payload) {
			t.Fatalf("content = %q, want %q", data, payload)
		}
		if runtime.GOOS != "windows" {
			info, err := os.Stat(target)
			if err != nil {
				t.Fatalf("stat target: %v", err)
			}
			if info.Mode().Perm() != 0o640 {
				t.Fatalf("perm = %o, want 640", info.Mode().Perm())
			}
		}
		entries, err := os.ReadDir(dir)
		if err != nil {
			t.Fatalf("readdir: %v", err)
		}
		if len(entries) != 1 || entries[0].Name() != "out.bin" {
			t.Fatalf("unexpected leftover files: %v", entries)
		}
	})

	t.Run("empty input", func(t *testing.T) {
		dir := t.TempDir()
		target := filepath.Join(dir, "empty.txt")
		wantSHA := sha256Hex(nil)

		n, gotSHA, err := WriteAtomicVerified(bytes.NewReader(nil), WriteAtomicOpts{
			TargetPath:  target,
			ExpectedSHA: wantSHA,
		})
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if n != 0 {
			t.Fatalf("written = %d, want 0", n)
		}
		if gotSHA != wantSHA {
			t.Fatalf("sha = %q, want %q", gotSHA, wantSHA)
		}
		data, err := os.ReadFile(target)
		if err != nil {
			t.Fatalf("read target: %v", err)
		}
		if len(data) != 0 {
			t.Fatalf("expected empty file, got %d bytes", len(data))
		}
	})

	t.Run("overwrites existing file atomically", func(t *testing.T) {
		dir := t.TempDir()
		target := filepath.Join(dir, "existing.txt")
		if err := os.WriteFile(target, []byte("old"), 0o644); err != nil {
			t.Fatalf("seed file: %v", err)
		}
		payload := []byte("new-content")
		if _, _, err := WriteAtomicVerified(bytes.NewReader(payload), WriteAtomicOpts{
			TargetPath: target,
		}); err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		got, err := os.ReadFile(target)
		if err != nil {
			t.Fatalf("read target: %v", err)
		}
		if !bytes.Equal(got, payload) {
			t.Fatalf("content = %q, want %q", got, payload)
		}
	})

	t.Run("checksum mismatch cleans up temp file", func(t *testing.T) {
		dir := t.TempDir()
		target := filepath.Join(dir, "bad.bin")
		payload := []byte("payload")
		wantSHA := sha256Hex(payload)

		n, gotSHA, err := WriteAtomicVerified(bytes.NewReader(payload), WriteAtomicOpts{
			TargetPath:  target,
			ExpectedSHA: strings.Repeat("0", 64),
		})
		if !errors.Is(err, ErrChecksumMismatch) {
			t.Fatalf("err = %v, want %v", err, ErrChecksumMismatch)
		}
		if n != 0 {
			t.Fatalf("written = %d, want 0", n)
		}
		if gotSHA != wantSHA {
			t.Fatalf("sha = %q, want %q", gotSHA, wantSHA)
		}
		if _, err := os.Stat(target); !os.IsNotExist(err) {
			t.Fatalf("target should not exist, stat err = %v", err)
		}
		entries, err := os.ReadDir(dir)
		if err != nil {
			t.Fatalf("readdir: %v", err)
		}
		if len(entries) != 0 {
			t.Fatalf("expected no temp files left, got %v", entries)
		}
	})

	t.Run("exceeds max bytes cleans up temp file", func(t *testing.T) {
		dir := t.TempDir()
		target := filepath.Join(dir, "big.bin")
		_, _, err := WriteAtomicVerified(bytes.NewReader([]byte("123456")), WriteAtomicOpts{
			TargetPath: target,
			MaxBytes:   5,
		})
		if !errors.Is(err, ErrTooLarge) {
			t.Fatalf("err = %v, want %v", err, ErrTooLarge)
		}
		if _, err := os.Stat(target); !os.IsNotExist(err) {
			t.Fatalf("target should not exist, stat err = %v", err)
		}
		entries, err := os.ReadDir(dir)
		if err != nil {
			t.Fatalf("readdir: %v", err)
		}
		if len(entries) != 0 {
			t.Fatalf("expected no temp files left, got %v", entries)
		}
	})

	t.Run("stream interrupted cleans up temp file", func(t *testing.T) {
		dir := t.TempDir()
		target := filepath.Join(dir, "err.bin")
		_, _, err := WriteAtomicVerified(errReader{err: errors.New("boom")}, WriteAtomicOpts{
			TargetPath: target,
		})
		if !errors.Is(err, ErrStreamInterrupted) {
			t.Fatalf("err = %v, want %v", err, ErrStreamInterrupted)
		}
		if _, err := os.Stat(target); !os.IsNotExist(err) {
			t.Fatalf("target should not exist, stat err = %v", err)
		}
		entries, err := os.ReadDir(dir)
		if err != nil {
			t.Fatalf("readdir: %v", err)
		}
		if len(entries) != 0 {
			t.Fatalf("expected no temp files left, got %v", entries)
		}
	})

	t.Run("missing parent dir returns error", func(t *testing.T) {
		target := filepath.Join(t.TempDir(), "no-such-dir", "file.bin")
		if _, _, err := WriteAtomicVerified(bytes.NewReader([]byte("x")), WriteAtomicOpts{
			TargetPath: target,
		}); err == nil {
			t.Fatal("expected error for missing parent directory, got nil")
		}
	})
}

func TestLocalRootResolver(t *testing.T) {
	base := t.TempDir()
	baseCanon := base
	if resolved, err := filepath.EvalSymlinks(base); err == nil {
		baseCanon = resolved
	}

	valid := []struct {
		rel  string
		want string
	}{
		{"a.txt", filepath.Join(baseCanon, "a.txt")},
		{"sub/dir/file.txt", filepath.Join(baseCanon, "sub", "dir", "file.txt")},
		{"./sub/file.txt", filepath.Join(baseCanon, "sub", "file.txt")},
		{"a/b/../c.txt", filepath.Join(baseCanon, "a", "c.txt")},
	}
	for _, tc := range valid {
		got, err := LocalRootResolver(base, tc.rel)
		if err != nil {
			t.Errorf("LocalRootResolver(%q, %q) unexpected error: %v", base, tc.rel, err)
			continue
		}
		if got != tc.want {
			t.Errorf("LocalRootResolver(%q, %q) = %q, want %q", base, tc.rel, got, tc.want)
		}
	}

	invalid := []string{
		"..",
		"../outside",
		"sub/../../outside",
		filepath.Join(baseCanon, "abs.txt"),
		"/etc/passwd",
	}
	for _, rel := range invalid {
		if _, err := LocalRootResolver(base, rel); !errors.Is(err, ErrPathEscapesRoot) {
			t.Errorf("LocalRootResolver(%q, %q) err = %v, want %v", base, rel, err, ErrPathEscapesRoot)
		}
	}
}

func TestPackAndExtractTarGzRoundTrip(t *testing.T) {
	src := t.TempDir()
	mustWrite := func(rel, content string, perm os.FileMode) {
		t.Helper()
		full := filepath.Join(src, rel)
		if err := os.MkdirAll(filepath.Dir(full), 0o755); err != nil {
			t.Fatalf("mkdir %s: %v", full, err)
		}
		if err := os.WriteFile(full, []byte(content), perm); err != nil {
			t.Fatalf("write %s: %v", full, err)
		}
	}

	mustWrite("hello.txt", "world", 0o644)
	mustWrite("empty.txt", "", 0o644)
	mustWrite("nested/script.sh", "#!/bin/sh\necho ok\n", 0o755)
	if err := os.MkdirAll(filepath.Join(src, "emptydir"), 0o755); err != nil {
		t.Fatalf("mkdir emptydir: %v", err)
	}
	// Excluded by default
	mustWrite(".git/config", "[core]\n", 0o644)
	mustWrite("node_modules/pkg/index.js", "module.exports = {}\n", 0o644)
	mustWrite("__pycache__/mod.pyc", "pyc", 0o644)
	mustWrite(".venv/bin/python", "py", 0o644)
	mustWrite("target/debug/app", "bin", 0o755)

	if runtime.GOOS != "windows" {
		if err := os.Symlink("../hello.txt", filepath.Join(src, "nested", "link-to-hello")); err != nil {
			t.Fatalf("create symlink: %v", err)
		}
	}

	t.Run("default exclusions", func(t *testing.T) {
		var buf bytes.Buffer
		if err := PackTarGzDir(&buf, src, false); err != nil {
			t.Fatalf("PackTarGzDir: %v", err)
		}

		dst := t.TempDir()
		count, err := ExtractTarGzSafe(&buf, dst, 0, nil)
		if err != nil {
			t.Fatalf("ExtractTarGzSafe: %v", err)
		}
		if count != 3 {
			t.Fatalf("extracted regular file count = %d, want 3", count)
		}

		gotHello, err := os.ReadFile(filepath.Join(dst, "hello.txt"))
		if err != nil || string(gotHello) != "world" {
			t.Fatalf("hello.txt = %q, err = %v", gotHello, err)
		}
		gotEmpty, err := os.ReadFile(filepath.Join(dst, "empty.txt"))
		if err != nil || len(gotEmpty) != 0 {
			t.Fatalf("empty.txt = %q, err = %v", gotEmpty, err)
		}
		if _, err := os.Stat(filepath.Join(dst, "emptydir")); err != nil {
			t.Fatalf("emptydir missing: %v", err)
		}
		for _, excluded := range []string{".git", "node_modules", "__pycache__", ".venv", "target"} {
			if _, err := os.Stat(filepath.Join(dst, excluded)); !os.IsNotExist(err) {
				t.Errorf("excluded entry %q should not exist, err = %v", excluded, err)
			}
		}
		if runtime.GOOS != "windows" {
			linkTarget, err := os.Readlink(filepath.Join(dst, "nested", "link-to-hello"))
			if err != nil {
				t.Fatalf("readlink: %v", err)
			}
			if linkTarget != "../hello.txt" {
				t.Fatalf("link target = %q, want ../hello.txt", linkTarget)
			}
		}
	})

	t.Run("includeAll includes default excluded dirs", func(t *testing.T) {
		var buf bytes.Buffer
		if err := PackTarGzDir(&buf, src, true); err != nil {
			t.Fatalf("PackTarGzDir(includeAll=true): %v", err)
		}

		dst := t.TempDir()
		count, err := ExtractTarGzSafe(&buf, dst, MaxArchiveBytes, LocalRootResolver)
		if err != nil {
			t.Fatalf("ExtractTarGzSafe: %v", err)
		}
		if count != 8 {
			t.Fatalf("extracted regular file count = %d, want 8", count)
		}
		for _, rel := range []string{
			".git/config",
			"node_modules/pkg/index.js",
			"__pycache__/mod.pyc",
			".venv/bin/python",
			"target/debug/app",
		} {
			if _, err := os.Stat(filepath.Join(dst, rel)); err != nil {
				t.Errorf("expected %q to be extracted: %v", rel, err)
			}
		}
	})
}

func TestPackTarGzEmptyAndMissingDir(t *testing.T) {
	t.Run("empty dir round-trip", func(t *testing.T) {
		src := t.TempDir()
		var buf bytes.Buffer
		if err := PackTarGzDir(&buf, src, false); err != nil {
			t.Fatalf("PackTarGzDir empty: %v", err)
		}
		dst := t.TempDir()
		count, err := ExtractTarGzSafe(&buf, dst, 0, nil)
		if err != nil {
			t.Fatalf("ExtractTarGzSafe empty: %v", err)
		}
		if count != 0 {
			t.Fatalf("count = %d, want 0", count)
		}
	})

	t.Run("missing root dir returns error", func(t *testing.T) {
		var buf bytes.Buffer
		missing := filepath.Join(t.TempDir(), "does-not-exist")
		if err := PackTarGzDir(&buf, missing, false); err == nil {
			t.Fatal("expected error for missing rootDir, got nil")
		}
	})
}

func TestExtractTarGzSafeEdgeAndErrorCases(t *testing.T) {
	t.Run("invalid gzip header", func(t *testing.T) {
		_, err := ExtractTarGzSafe(bytes.NewReader([]byte("not a gzip")), t.TempDir(), 0, nil)
		if !errors.Is(err, ErrUnsupportedTarEntry) {
			t.Fatalf("err = %v, want %v", err, ErrUnsupportedTarEntry)
		}
	})

	t.Run("invalid tar header inside gzip", func(t *testing.T) {
		var buf bytes.Buffer
		gz := gzip.NewWriter(&buf)
		if _, err := gz.Write(bytes.Repeat([]byte("X"), 1024)); err != nil {
			t.Fatalf("write corrupt tar bytes: %v", err)
		}
		if err := gz.Close(); err != nil {
			t.Fatalf("close gzip: %v", err)
		}
		_, err := ExtractTarGzSafe(&buf, t.TempDir(), 0, nil)
		if !errors.Is(err, ErrUnsupportedTarEntry) {
			t.Fatalf("err = %v, want %v", err, ErrUnsupportedTarEntry)
		}
	})

	t.Run("dot entries skipped and TypeRegA with zero mode extracted", func(t *testing.T) {
		data := buildTarGz(t, func(tw *tar.Writer) {
			for _, name := range []string{".", "./"} {
				if err := tw.WriteHeader(&tar.Header{
					Name:     name,
					Typeflag: tar.TypeDir,
					Mode:     0o755,
				}); err != nil {
					t.Fatalf("write dot header: %v", err)
				}
			}
			body := []byte("legacy")
			if err := tw.WriteHeader(&tar.Header{
				Name:     "legacy.txt",
				Typeflag: tar.TypeRegA,
				Mode:     0,
				Size:     int64(len(body)),
			}); err != nil {
				t.Fatalf("write TypeRegA header: %v", err)
			}
			if _, err := tw.Write(body); err != nil {
				t.Fatalf("write body: %v", err)
			}
		})

		dst := t.TempDir()
		count, err := ExtractTarGzSafe(bytes.NewReader(data), dst, 0, nil)
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if count != 1 {
			t.Fatalf("count = %d, want 1", count)
		}
		got, err := os.ReadFile(filepath.Join(dst, "legacy.txt"))
		if err != nil || string(got) != "legacy" {
			t.Fatalf("legacy.txt = %q, err = %v", got, err)
		}
	})

	t.Run("path traversal entry rejected", func(t *testing.T) {
		for _, badName := range []string{"../escape.txt", "/tmp/escape.txt", "sub/../../escape.txt"} {
			data := buildTarGz(t, func(tw *tar.Writer) {
				body := []byte("bad")
				if err := tw.WriteHeader(&tar.Header{
					Name:     badName,
					Typeflag: tar.TypeReg,
					Mode:     0o644,
					Size:     int64(len(body)),
				}); err != nil {
					t.Fatalf("write header: %v", err)
				}
				if _, err := io.Copy(tw, bytes.NewReader(body)); err != nil {
					t.Fatalf("write body: %v", err)
				}
			})

			_, err := ExtractTarGzSafe(bytes.NewReader(data), t.TempDir(), 0, nil)
			if !errors.Is(err, ErrPathEscapesRoot) {
				t.Errorf("name %q: err = %v, want %v", badName, err, ErrPathEscapesRoot)
			}
		}
	})

	t.Run("unsupported tar entry type rejected", func(t *testing.T) {
		data := buildTarGz(t, func(tw *tar.Writer) {
			if err := tw.WriteHeader(&tar.Header{
				Name:     "pipe",
				Typeflag: tar.TypeFifo,
				Mode:     0o644,
			}); err != nil {
				t.Fatalf("write fifo header: %v", err)
			}
		})
		_, err := ExtractTarGzSafe(bytes.NewReader(data), t.TempDir(), 0, nil)
		if !errors.Is(err, ErrUnsupportedTarEntry) {
			t.Fatalf("err = %v, want %v", err, ErrUnsupportedTarEntry)
		}
	})

	t.Run("symlink escape rejected", func(t *testing.T) {
		for _, badLink := range []struct {
			name   string
			target string
		}{
			{"abs-link", "/etc/passwd"},
			{"rel-escape", "../outside"},
			{"nested/rel-escape", "../../outside"},
		} {
			data := buildTarGz(t, func(tw *tar.Writer) {
				if err := tw.WriteHeader(&tar.Header{
					Name:     badLink.name,
					Typeflag: tar.TypeSymlink,
					Linkname: badLink.target,
				}); err != nil {
					t.Fatalf("write symlink header: %v", err)
				}
			})
			_, err := ExtractTarGzSafe(bytes.NewReader(data), t.TempDir(), 0, nil)
			if !errors.Is(err, ErrPathEscapesRoot) {
				t.Errorf("symlink %q -> %q: err = %v, want %v", badLink.name, badLink.target, err, ErrPathEscapesRoot)
			}
		}
	})

	t.Run("cumulative maxBytes limit enforced", func(t *testing.T) {
		data := buildTarGz(t, func(tw *tar.Writer) {
			for _, f := range []struct {
				name string
				body string
			}{
				{"a.txt", "12345"},
				{"b.txt", "67890"},
			} {
				if err := tw.WriteHeader(&tar.Header{
					Name:     f.name,
					Typeflag: tar.TypeReg,
					Mode:     0o644,
					Size:     int64(len(f.body)),
				}); err != nil {
					t.Fatalf("write header: %v", err)
				}
				if _, err := tw.Write([]byte(f.body)); err != nil {
					t.Fatalf("write body: %v", err)
				}
			}
		})

		count, err := ExtractTarGzSafe(bytes.NewReader(data), t.TempDir(), 8, nil)
		if !errors.Is(err, ErrTooLarge) {
			t.Fatalf("err = %v, want %v", err, ErrTooLarge)
		}
		if count != 1 {
			t.Fatalf("count = %d, want 1 before hitting quota", count)
		}
	})

	t.Run("custom resolver error propagated", func(t *testing.T) {
		sentinel := errors.New("custom resolve failure")
		data := buildTarGz(t, func(tw *tar.Writer) {
			body := []byte("x")
			if err := tw.WriteHeader(&tar.Header{
				Name:     "x.txt",
				Typeflag: tar.TypeReg,
				Mode:     0o644,
				Size:     int64(len(body)),
			}); err != nil {
				t.Fatalf("write header: %v", err)
			}
			if _, err := tw.Write(body); err != nil {
				t.Fatalf("write body: %v", err)
			}
		})
		_, err := ExtractTarGzSafe(bytes.NewReader(data), t.TempDir(), 0, func(string, string) (string, error) {
			return "", sentinel
		})
		if !errors.Is(err, sentinel) {
			t.Fatalf("err = %v, want %v", err, sentinel)
		}
	})
}
