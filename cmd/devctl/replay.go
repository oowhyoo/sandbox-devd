package main

import (
	"bytes"
	"compress/gzip"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
)

const (
	hdrLocalBodyFile = "X-Devctl-Local-Body-File"
	hdrBodyGzip      = "X-Devctl-Body-Gzip"
	hdrDevctlPrefix  = "x-devctl-"
)

type replayBody struct {
	data       []byte
	localPath  string
	rawSize    int64
	gzipBody   bool
	replayable bool
}

func readReplayBody(r *http.Request) (replayBody, error) {
	if p := strings.TrimSpace(r.Header.Get(hdrLocalBodyFile)); p != "" {
		return readLocalFileReplayBody(r, p)
	}
	if r.Body == nil || (r.ContentLength == 0 && r.Method == http.MethodGet) {
		return replayBody{replayable: true}, nil
	}
	if r.ContentLength < 0 || r.ContentLength > maxBufferedRetryLen {
		return replayBody{replayable: false}, nil
	}
	buf, err := io.ReadAll(io.LimitReader(r.Body, maxBufferedRetryLen+1))
	if err != nil {
		return replayBody{}, err
	}
	return replayBody{data: buf, replayable: int64(len(buf)) <= maxBufferedRetryLen}, nil
}

func readLocalFileReplayBody(r *http.Request, path string) (replayBody, error) {
	info, err := os.Stat(path)
	if err != nil {
		return replayBody{}, fmt.Errorf("stat local body file: %w", err)
	}
	if !info.Mode().IsRegular() {
		return replayBody{}, fmt.Errorf("local body file is not a regular file: %s", path)
	}
	if r.Body != nil {
		_, _ = io.Copy(io.Discard, r.Body)
	}
	return replayBody{
		localPath:  path,
		rawSize:    info.Size(),
		gzipBody:   r.Header.Get(hdrBodyGzip) == "1",
		replayable: true,
	}, nil
}

func openLocalGzipStream(path string) (io.ReadCloser, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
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
	return pr, nil
}

func (b replayBody) openForAttempt(fallback io.Reader) (io.Reader, int64, bool, error) {
	if b.localPath != "" {
		if b.gzipBody {
			rc, err := openLocalGzipStream(b.localPath)
			return rc, -1, true, err
		}
		f, err := os.Open(b.localPath)
		return f, b.rawSize, false, err
	}
	if b.replayable {
		if len(b.data) > 0 {
			return bytes.NewReader(b.data), int64(len(b.data)), false, nil
		}
		return nil, 0, false, nil
	}
	return fallback, -2, false, nil
}

func isInternalDevctlHeader(name string) bool {
	canon := http.CanonicalHeaderKey(name)
	return canon == http.CanonicalHeaderKey(hdrLocalBodyFile) || canon == http.CanonicalHeaderKey(hdrBodyGzip)
}

func copyRequestHeaders(dst, src http.Header, token string) {
	for k, vals := range src {
		if hopByHopHeaders[http.CanonicalHeaderKey(k)] || isInternalDevctlHeader(k) {
			continue
		}
		for _, v := range vals {
			dst.Add(k, v)
		}
	}
	dst.Set("User-Agent", userAgent)
	dst.Set("Authorization", "Bearer "+token)
}
