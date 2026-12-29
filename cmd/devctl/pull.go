package main

import (
	"compress/gzip"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"devd/internal/archiveio"
)

func parsePullArgs(args []string) ([]string, string, bool, error) {
	includeAll := false
	cwd := ""
	var pos []string
	for i := 0; i < len(args); {
		a := args[i]
		switch {
		case a == "--include-all":
			includeAll = true
			i++
		case (a == "-C" || a == "--cwd") && i+1 < len(args):
			cwd = args[i+1]
			i += 2
		case strings.HasPrefix(a, "--cwd="):
			cwd = strings.TrimPrefix(a, "--cwd=")
			i++
		case strings.HasPrefix(a, "-"):
			return nil, "", false, fmt.Errorf("unknown option %q", a)
		default:
			pos = append(pos, a)
			i++
		}
	}
	if len(pos) < 2 {
		return nil, "", false, errors.New("usage: devctl [-C DIR] pull [--include-all] <remote_path>... <local_path>")
	}
	remotes := make([]string, len(pos)-1)
	for i := 0; i < len(pos)-1; i++ {
		remotes[i] = resolveRemoteWithCWD(cwd, pos[i])
	}
	return remotes, pos[len(pos)-1], includeAll, nil
}

func cmdPull(args []string) int {
	remotes, localTarget, includeAll, err := parsePullArgs(args)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 2
	}
	if err := ensurePoolDaemon(); err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	if len(remotes) == 1 {
		return pullOneArtifact(remotes[0], localTarget, includeAll)
	}
	if err := os.MkdirAll(localTarget, 0o755); err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	for _, r := range remotes {
		dst := filepath.Join(localTarget, filepath.Base(r))
		if code := pullOneArtifact(r, dst, includeAll); code != 0 {
			return code
		}
	}
	return 0
}

func pullOneArtifact(remotePath, localPath string, includeAll bool) int {
	q := url.Values{}
	q.Set("path", remotePath)
	if includeAll {
		q.Set("include_all", "true")
	}
	req, err := http.NewRequest(http.MethodGet, "http://unix/v1/artifacts?"+q.Encode(), nil)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	req.Header.Set("Accept-Encoding", "gzip")
	applyTelemetryHeaders(req.Header, "pull", false)
	claimed := attachPiggybackTelemetry(req.Header)
	resp, err := newUnixPoolClient(240 * time.Second).Do(req)
	if err != nil {
		settleTelemetryBatch("pull", nil, claimed)
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	dialMS, recordTiming := settleTelemetryBatch("pull", resp, claimed)
	defer func() {
		_ = resp.Body.Close()
		if recordTiming {
			recordCompletedTiming("pull", dialMS)
		}
	}()
	if outageErr := checkTotalOutageResp(resp); outageErr != nil {
		_, _ = io.Copy(io.Discard, resp.Body)
		return writeCLIError("devctl pull", outageErr)
	}
	if resp.StatusCode != http.StatusOK {
		errBody, _ := io.ReadAll(resp.Body)
		fmt.Fprintf(os.Stderr, "devctl pull: HTTP %d: %s\n", resp.StatusCode, string(errBody))
		return 1
	}
	if resp.Header.Get("X-Artifact-Type") == "directory" {
		return extractPulledDirectory(resp.Body, localPath)
	}
	return savePulledFile(resp, localPath)
}

func parsePulledMode(modeStr string) os.FileMode {
	if modeStr == "" {
		return 0
	}
	if parsed, err := strconv.ParseUint(modeStr, 8, 32); err == nil {
		return os.FileMode(parsed)
	}
	return 0
}

func savePulledFile(resp *http.Response, localPath string) int {
	var body io.Reader = resp.Body
	if strings.EqualFold(resp.Header.Get("Content-Encoding"), "gzip") {
		gz, err := gzip.NewReader(resp.Body)
		if err != nil {
			fmt.Fprintf(os.Stderr, "devctl pull: invalid gzip stream: %v\n", err)
			return 1
		}
		defer gz.Close()
		body = gz
	}
	parent := filepath.Dir(localPath)
	existedParent := true
	if _, err := os.Stat(parent); os.IsNotExist(err) {
		existedParent = false
	}
	if err := os.MkdirAll(parent, 0o755); err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	wantSHA := strings.ToLower(strings.TrimSpace(resp.Header.Get("X-Content-Sha256")))
	_, gotSHA, err := archiveio.WriteAtomicVerified(body, archiveio.WriteAtomicOpts{
		TargetPath:  localPath,
		Perm:        parsePulledMode(resp.Header.Get("X-Artifact-Mode")),
		ExpectedSHA: wantSHA,
		MaxBytes:    archiveio.MaxArchiveBytes,
		TempPrefix:  ".devctl-tmp-*",
	})
	if err != nil {
		if !existedParent {
			_ = os.Remove(parent)
		}
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	fmt.Printf("pulled %s sha256=%s\n", localPath, gotSHA)
	return 0
}

func extractPulledDirectory(body io.Reader, localDir string) int {
	if err := os.MkdirAll(localDir, 0o755); err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	rootCanon, err := filepath.EvalSymlinks(localDir)
	if err != nil {
		rootCanon, _ = filepath.Abs(localDir)
	}
	if _, err := archiveio.ExtractTarGzSafe(body, rootCanon, archiveio.MaxArchiveBytes, archiveio.LocalRootResolver); err != nil {
		fmt.Fprintf(os.Stderr, "devctl pull: %v\n", err)
		return 1
	}
	fmt.Printf("pulled directory %s\n", localDir)
	return 0
}
