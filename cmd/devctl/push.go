package main

import (
	"compress/gzip"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"

	"devd/internal/archiveio"
)

func shouldGzipFile(path string, size int64) bool {
	if size < archiveio.MinGzipBytes {
		return false
	}
	return archiveio.ShouldCompressExt(path)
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

type pushOpts struct {
	localPath  string
	remotePath string
	mode       string
	includeAll bool
}

func parsePushArgs(args []string) (pushOpts, error) {
	var opts pushOpts
	var pos []string
	for i := 0; i < len(args); {
		switch {
		case args[i] == "--include-all":
			opts.includeAll = true
			i++
		case args[i] == "--mode" && i+1 < len(args):
			opts.mode = args[i+1]
			i += 2
		case strings.HasPrefix(args[i], "--mode="):
			opts.mode = strings.TrimPrefix(args[i], "--mode=")
			i++
		case strings.HasPrefix(args[i], "-"):
			return opts, fmt.Errorf("unknown option %q", args[i])
		default:
			pos = append(pos, args[i])
			i++
		}
	}
	if len(pos) != 2 {
		return opts, errors.New("usage: devctl push [--include-all] <local_path> <remote_path> [--mode OCTAL]")
	}
	opts.localPath = pos[0]
	opts.remotePath = normalizeRemotePath(pos[1])
	return opts, nil
}

func cmdPush(args []string) int {
	opts, err := parsePushArgs(args)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl push: %v\n", err)
		return 2
	}
	info, err := os.Stat(opts.localPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl push: path does not exist: %s\n", opts.localPath)
		return 1
	}
	if info.IsDir() {
		return pushTarDirectory(opts.localPath, opts.remotePath, opts.includeAll)
	}
	digest, size, err := sha256File(opts.localPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl push: %v\n", err)
		return 1
	}
	mode := opts.mode
	if mode == "" {
		mode = fmt.Sprintf("%04o", info.Mode().Perm())
	}
	resp, body, err := putSingleFileViaPool(opts.localPath, opts.remotePath, mode, digest, size)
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

func pushTarDirectory(localDir, remoteDir string, includeAll bool) int {
	tmpTar, err := os.CreateTemp("", "devctl-push-*.tar.gz")
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl push: %v\n", err)
		return 1
	}
	tarName := tmpTar.Name()
	defer os.Remove(tarName)
	if err := archiveio.PackTarGzDir(tmpTar, localDir, includeAll); err != nil {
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
