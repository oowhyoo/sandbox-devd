package main

import (
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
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

func putLocalFileViaPool(localPath, queryStr, digest string, gzipBody bool, timeout time.Duration) (*http.Response, []byte, error) {
	if err := ensurePoolDaemon(); err != nil {
		return nil, nil, err
	}
	absPath, err := filepath.Abs(localPath)
	if err != nil {
		return nil, nil, err
	}
	req, err := http.NewRequest(http.MethodPut, "http://unix/v1/artifacts?"+queryStr, nil)
	if err != nil {
		return nil, nil, err
	}
	req.Header.Set("Content-Type", "application/octet-stream")
	req.Header.Set("X-Content-Sha256", digest)
	req.Header.Set(hdrLocalBodyFile, absPath)
	applyTelemetryHeaders(req.Header, "push", false)
	claimed := attachPiggybackTelemetry(req.Header)
	if gzipBody {
		req.Header.Set(hdrBodyGzip, "1")
	}
	resp, err := newUnixPoolClient(timeout).Do(req)
	if err != nil {
		settleTelemetryBatch("push", nil, claimed)
		return nil, nil, err
	}
	dialMS, recordTiming := settleTelemetryBatch("push", resp, claimed)
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if recordTiming {
		recordCompletedTiming("push", dialMS)
	}
	if outageErr := checkTotalOutageResp(resp); outageErr != nil {
		return nil, nil, outageErr
	}
	return resp, body, nil
}

type pushOpts struct {
	localPath  string
	remotePath string
	cwd        string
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
		case (args[i] == "-C" || args[i] == "--cwd") && i+1 < len(args):
			opts.cwd = args[i+1]
			i += 2
		case strings.HasPrefix(args[i], "--cwd="):
			opts.cwd = strings.TrimPrefix(args[i], "--cwd=")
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
		return opts, errors.New("usage: devctl [-C DIR] push [--include-all] <local_path> <remote_path> [--mode OCTAL]")
	}
	opts.localPath = pos[0]
	opts.remotePath = resolveRemoteWithCWD(opts.cwd, pos[1])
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
	q := url.Values{}
	q.Set("path", opts.remotePath)
	q.Set("format", "raw")
	q.Set("mode", mode)
	resp, body, err := putLocalFileViaPool(opts.localPath, q.Encode(), digest, shouldGzipFile(opts.localPath, size), 180*time.Second)
	if err != nil {
		return writeCLIError("devctl push", err)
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

func uploadStagedTarGz(tarPath, remoteDir, errPrefix string) (int, int64, string) {
	digest, size, err := sha256File(tarPath)
	if err != nil {
		fmt.Fprintf(os.Stderr, "%s: %v\n", errPrefix, err)
		return 1, 0, ""
	}
	q := url.Values{}
	q.Set("path", remoteDir)
	q.Set("format", "tar.gz")
	resp, body, err := putLocalFileViaPool(tarPath, q.Encode(), digest, false, 240*time.Second)
	if err != nil {
		return writeCLIError(errPrefix, err), 0, ""
	}
	if resp.StatusCode != http.StatusOK {
		fmt.Fprintf(os.Stderr, "%s: HTTP %d: %s\n", errPrefix, resp.StatusCode, string(body))
		return 1, 0, ""
	}
	return 0, size, digest
}
