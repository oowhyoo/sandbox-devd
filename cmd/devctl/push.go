package main

import (
	"archive/tar"
	"compress/gzip"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

func shouldGzipFile(path string, size int64) bool {
	if size < minGzipBytes {
		return false
	}
	return !precompressedExts[strings.ToLower(filepath.Ext(path))]
}

func openRawOrGzipReader(localPath string, size int64) (io.ReadCloser, bool, error) {
	f, err := os.Open(localPath)
	if err != nil {
		return nil, false, err
	}
	if !shouldGzipFile(localPath, size) {
		return f, false, nil
	}
	pr, pw := io.Pipe()
	go func() {
		defer f.Close()
		gzw, _ := gzip.NewWriterLevel(pw, 3)
		_, copyErr := io.Copy(gzw, f)
		closeErr := gzw.Close()
		if copyErr != nil {
			_ = pw.CloseWithError(copyErr)
			return
		}
		_ = pw.CloseWithError(closeErr)
	}()
	return pr, true, nil
}

type singleUploadSpec struct {
	localPath  string
	remotePath string
	mode       string
	digest     string
	size       int64
}

func sendSinglePutOnce(spec singleUploadSpec, queryStr string) (*http.Response, []byte, error) {
	rc, gz, err := openRawOrGzipReader(spec.localPath, spec.size)
	if err != nil {
		return nil, nil, err
	}
	req, err := http.NewRequest(http.MethodPut, "http://unix/v1/artifacts?"+queryStr, rc)
	if err != nil {
		_ = rc.Close()
		return nil, nil, err
	}
	req.Header.Set("Content-Type", "application/octet-stream")
	req.Header.Set("X-Content-Sha256", spec.digest)
	if gz {
		req.Header.Set("Content-Encoding", "gzip")
	} else {
		req.ContentLength = spec.size
	}
	resp, err := newUnixPoolClient(180 * time.Second).Do(req)
	if err != nil {
		return nil, nil, err
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	return resp, body, nil
}

func putSingleFileViaPool(localPath, remotePath, mode, digest string, size int64) (*http.Response, []byte, error) {
	if err := ensurePoolDaemon(); err != nil {
		return nil, nil, err
	}
	q := url.Values{}
	q.Set("path", remotePath)
	q.Set("format", "raw")
	q.Set("mode", mode)
	spec := singleUploadSpec{localPath: localPath, remotePath: remotePath, mode: mode, digest: digest, size: size}
	resp, body, err := sendSinglePutOnce(spec, q.Encode())
	if err != nil || isFailoverStatus(resp.StatusCode) {
		return sendSinglePutOnce(spec, q.Encode())
	}
	return resp, body, nil
}

func parsePushArgs(args []string) (string, string, string, error) {
	mode := ""
	var pos []string
	for i := 0; i < len(args); {
		if args[i] == "--mode" && i+1 < len(args) {
			mode = args[i+1]
			i += 2
		} else if strings.HasPrefix(args[i], "--mode=") {
			mode = strings.TrimPrefix(args[i], "--mode=")
			i++
		} else {
			pos = append(pos, args[i])
			i++
		}
	}
	if len(pos) != 2 {
		return "", "", "", errors.New("usage: devctl push <local_path> <remote_path> [--mode OCTAL]")
	}
	return pos[0], normalizeRemotePath(pos[1]), mode, nil
}

func cmdPush(args []string) int {
	localPath, remotePath, mode, err := parsePushArgs(args)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl push: %v\n", err)
		return 2
	}
	info, err := os.Stat(localPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl push: path does not exist: %s\n", localPath)
		return 1
	}
	if info.IsDir() {
		return pushTarDirectory(localPath, remotePath)
	}
	digest, size, err := sha256File(localPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl push: %v\n", err)
		return 1
	}
	if mode == "" {
		mode = fmt.Sprintf("%04o", info.Mode().Perm())
	}
	resp, body, err := putSingleFileViaPool(localPath, remotePath, mode, digest, size)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl push: %v\n", err)
		return 1
	}
	if resp.StatusCode != http.StatusOK {
		fmt.Fprintf(os.Stderr, "devctl push: HTTP %d: %s\n", resp.StatusCode, string(body))
		return 1
	}
	fmt.Printf("pushed %d bytes sha256=%s\n", size, digest)
	return 0
}

func pushTarDirectory(localDir, remoteDir string) int {
	tmpTar, err := os.CreateTemp("", "devctl-push-*.tar.gz")
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl push: %v\n", err)
		return 1
	}
	tarName := tmpTar.Name()
	defer os.Remove(tarName)
	if err := packDirectoryToTarGz(localDir, tmpTar); err != nil {
		_ = tmpTar.Close()
		fmt.Fprintf(os.Stderr, "devctl push: %v\n", err)
		return 1
	}
	_ = tmpTar.Close()
	code, size, digest := uploadStagedTarGz(tarName, remoteDir, "devctl push")
	if code == 0 {
		fmt.Printf("pushed directory %d bytes sha256=%s\n", size, digest)
	}
	return code
}

func packDirectoryToTarGz(localDir string, dst io.Writer) error {
	gzw, _ := gzip.NewWriterLevel(dst, 3)
	defer gzw.Close()
	tw := tar.NewWriter(gzw)
	defer tw.Close()
	return filepath.WalkDir(localDir, func(path string, d fs.DirEntry, walkErr error) error {
		if walkErr != nil || path == localDir {
			return walkErr
		}
		return writeLocalTarEntry(tw, localDir, path, d)
	})
}

func writeLocalTarEntry(tw *tar.Writer, baseDir, fullPath string, d fs.DirEntry) error {
	info, err := d.Info()
	if err != nil {
		return err
	}
	rel, err := filepath.Rel(baseDir, fullPath)
	if err != nil {
		return err
	}
	linkTarget := ""
	if info.Mode()&os.ModeSymlink != 0 {
		linkTarget, _ = os.Readlink(fullPath)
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
	f, err := os.Open(fullPath)
	if err != nil {
		return err
	}
	defer f.Close()
	_, err = io.Copy(tw, f)
	return err
}

func sendTarPutOnce(tarPath, queryStr, digest string, size int64) (*http.Response, []byte, error) {
	f, err := os.Open(tarPath)
	if err != nil {
		return nil, nil, err
	}
	defer f.Close()
	req, err := http.NewRequest(http.MethodPut, "http://unix/v1/artifacts?"+queryStr, f)
	if err != nil {
		return nil, nil, err
	}
	req.ContentLength = size
	req.Header.Set("Content-Type", "application/octet-stream")
	req.Header.Set("X-Content-Sha256", digest)
	resp, err := newUnixPoolClient(240 * time.Second).Do(req)
	if err != nil {
		return nil, nil, err
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	return resp, body, nil
}

func uploadStagedTarGz(tarPath, remoteDir, errPrefix string) (int, int64, string) {
	if err := ensurePoolDaemon(); err != nil {
		fmt.Fprintf(os.Stderr, "%s: %v\n", errPrefix, err)
		return 1, 0, ""
	}
	digest, size, err := sha256File(tarPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "%s: %v\n", errPrefix, err)
		return 1, 0, ""
	}
	q := url.Values{}
	q.Set("path", remoteDir)
	q.Set("format", "tar.gz")
	qStr := q.Encode()
	resp, body, err := sendTarPutOnce(tarPath, qStr, digest, size)
	if err != nil || isFailoverStatus(resp.StatusCode) {
		resp, body, err = sendTarPutOnce(tarPath, qStr, digest, size)
	}
	if err != nil {
		fmt.Fprintf(os.Stderr, "%s: %v\n", errPrefix, err)
		return 1, 0, ""
	}
	if resp.StatusCode != http.StatusOK {
		fmt.Fprintf(os.Stderr, "%s: HTTP %d: %s\n", errPrefix, resp.StatusCode, string(body))
		return 1, 0, ""
	}
	return 0, size, digest
}
