package archiveio

import (
	"archive/tar"
	"compress/gzip"
	"errors"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
)

type ResolveEntryFunc func(baseCanon, relName string) (string, error)

func LocalRootResolver(baseCanon, relName string) (string, error) {
	baseAbs, err := filepath.Abs(baseCanon)
	if err != nil {
		return "", err
	}
	if resolved, evalErr := filepath.EvalSymlinks(baseAbs); evalErr == nil {
		baseAbs = resolved
	}
	if filepath.IsAbs(relName) {
		return "", ErrPathEscapesRoot
	}
	cleanRel := filepath.Clean(filepath.FromSlash(relName))
	if cleanRel == ".." || strings.HasPrefix(cleanRel, ".."+string(os.PathSeparator)) {
		return "", ErrPathEscapesRoot
	}
	dst := filepath.Join(baseAbs, cleanRel)
	rel, err := filepath.Rel(baseAbs, dst)
	if err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(os.PathSeparator)) {
		return "", ErrPathEscapesRoot
	}
	return dst, nil
}

func shouldSkipEntry(d fs.DirEntry, includeAll bool) (bool, error) {
	if includeAll || !DefaultExcludedNames[d.Name()] {
		return false, nil
	}
	if d.IsDir() {
		return true, filepath.SkipDir
	}
	return true, nil
}

func PackTarGzDir(w io.Writer, rootDir string, includeAll bool) error {
	gz := gzip.NewWriter(w)
	tw := tar.NewWriter(gz)
	walkErr := filepath.WalkDir(rootDir, func(path string, d fs.DirEntry, err error) error {
		if err != nil || path == rootDir {
			return err
		}
		if skip, skipErr := shouldSkipEntry(d, includeAll); skip {
			return skipErr
		}
		return appendTarEntry(tw, rootDir, path, d)
	})
	closeTarErr := tw.Close()
	closeGzErr := gz.Close()
	if walkErr != nil {
		return walkErr
	}
	if closeTarErr != nil {
		return closeTarErr
	}
	return closeGzErr
}

func appendTarEntry(tw *tar.Writer, rootDir, path string, d fs.DirEntry) error {
	info, err := d.Info()
	if err != nil {
		return err
	}
	rel, err := filepath.Rel(rootDir, path)
	if err != nil {
		return err
	}
	var linkTarget string
	if info.Mode()&os.ModeSymlink != 0 {
		linkTarget, _ = os.Readlink(path)
	}
	hdr, err := tar.FileInfoHeader(info, linkTarget)
	if err != nil {
		return err
	}
	hdr.Name = filepath.ToSlash(rel)
	if info.IsDir() && !strings.HasSuffix(hdr.Name, "/") {
		hdr.Name += "/"
	}
	if err := tw.WriteHeader(hdr); err != nil {
		return err
	}
	if !info.Mode().IsRegular() {
		return nil
	}
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	defer f.Close()
	_, err = io.Copy(tw, f)
	return err
}

func ExtractTarGzSafe(r io.Reader, baseCanon string, maxBytes int64, resolve ResolveEntryFunc) (int, error) {
	if maxBytes <= 0 {
		maxBytes = MaxArchiveBytes
	}
	if resolve == nil {
		resolve = LocalRootResolver
	}
	gz, err := gzip.NewReader(r)
	if err != nil {
		return 0, ErrUnsupportedTarEntry
	}
	defer gz.Close()

	tr := tar.NewReader(gz)
	count := 0
	remaining := maxBytes
	for {
		hdr, err := tr.Next()
		if errors.Is(err, io.EOF) {
			return count, nil
		}
		if err != nil {
			return count, ErrUnsupportedTarEntry
		}
		if hdr.Name == "." || hdr.Name == "./" {
			continue
		}
		written, err := extractSingleEntry(tr, hdr, baseCanon, resolve, &remaining)
		if err != nil {
			return count, err
		}
		count += written
	}
}

func extractSingleEntry(tr *tar.Reader, hdr *tar.Header, baseCanon string, resolve ResolveEntryFunc, remaining *int64) (int, error) {
	dst, err := resolve(baseCanon, hdr.Name)
	if err != nil {
		return 0, err
	}
	switch hdr.Typeflag {
	case tar.TypeDir:
		perm := os.FileMode(hdr.Mode)&0o777 | 0o700
		return 0, os.MkdirAll(dst, perm)
	case tar.TypeReg, tar.TypeRegA:
		return 1, writeTarRegularFile(tr, dst, os.FileMode(hdr.Mode)&0o777, remaining)
	case tar.TypeSymlink:
		return 0, writeTarSymlink(hdr, dst, baseCanon, resolve)
	default:
		return 0, ErrUnsupportedTarEntry
	}
}

func writeTarRegularFile(r io.Reader, dst string, perm os.FileMode, remaining *int64) error {
	if perm == 0 {
		perm = 0o644
	}
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
		return err
	}
	n, _, err := WriteAtomicVerified(r, WriteAtomicOpts{
		TargetPath: dst,
		Perm:       perm,
		MaxBytes:   *remaining,
		TempPrefix: ".devd-tmp-*",
	})
	if err != nil {
		return err
	}
	*remaining -= n
	return nil
}

func writeTarSymlink(hdr *tar.Header, dst, baseCanon string, resolve ResolveEntryFunc) error {
	if filepath.IsAbs(hdr.Linkname) {
		return ErrPathEscapesRoot
	}
	relDir, err := filepath.Rel(baseCanon, filepath.Dir(dst))
	if err != nil {
		return ErrPathEscapesRoot
	}
	relTarget := filepath.Join(relDir, hdr.Linkname)
	if _, err := resolve(baseCanon, relTarget); err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(dst), 0o755); err != nil {
		return err
	}
	_ = os.Remove(dst)
	return os.Symlink(hdr.Linkname, dst)
}
