package main

import (
	"bytes"
	"compress/gzip"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"time"
)

func clientTargetQuery() string {
	return "os=" + runtime.GOOS + "&arch=" + runtime.GOARCH
}

func currentExecutableInfo() (string, string, error) {
	exe, err := os.Executable()
	if err != nil {
		return "", "", err
	}
	if realExe, err := filepath.EvalSymlinks(exe); err == nil {
		exe = realExe
	}
	sum, _, err := sha256File(exe)
	if err != nil {
		return exe, "", err
	}
	return exe, sum, nil
}

func selfUpdateFromPool(wantSHA string) (bool, error) {
	if os.Getenv("DEVCTL_NO_SELF_UPDATE") == "1" || wantSHA == "" {
		return false, nil
	}
	exe, curSHA, err := currentExecutableInfo()
	if err != nil || exe == "" {
		return false, err
	}
	if strings.EqualFold(wantSHA, curSHA) {
		return false, nil
	}
	if err := ensurePoolDaemon(); err != nil {
		return false, err
	}
	req, err := http.NewRequest(http.MethodGet, "http://unix/v1/client?"+clientTargetQuery(), nil)
	if err != nil {
		return false, err
	}
	req.Header.Set("Accept-Encoding", "gzip")
	applyTelemetryHeaders(req.Header, "self-update", false)
	resp, err := newUnixPoolClient(60 * time.Second).Do(req)
	if err != nil {
		return false, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return false, fmt.Errorf("HTTP %d from /v1/client", resp.StatusCode)
	}
	if err := applyBinaryUpdate(resp, exe, wantSHA); err != nil {
		return false, err
	}
	_ = stopPoolDaemon()
	return true, nil
}

func (d *poolDaemon) maybeSelfUpdate(baseURL, wantSHA string) {
	if os.Getenv("DEVCTL_NO_SELF_UPDATE") == "1" || wantSHA == "" || d.selfPath == "" {
		return
	}
	if !d.updating.CompareAndSwap(false, true) {
		return
	}
	defer d.updating.Store(false)
	if strings.EqualFold(wantSHA, d.selfSHA256) {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, baseURL+"/v1/client?"+clientTargetQuery(), nil)
	if err != nil {
		return
	}
	copyRequestHeaders(req.Header, nil, d.currentConfig().Token)
	req.Header.Set("Accept-Encoding", "gzip")
	resp, err := d.clientFor(baseURL).Do(req)
	if err != nil {
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return
	}
	if applyBinaryUpdate(resp, d.selfPath, wantSHA) == nil {
		d.selfSHA256 = strings.ToLower(wantSHA)
		d.needRestart.Store(true)
		if d.activeReqs.Load() == 0 {
			d.closeServer()
		}
	}
}

func applyBinaryUpdate(resp *http.Response, targetPath, wantSHA string) error {
	var reader io.Reader = resp.Body
	if strings.EqualFold(resp.Header.Get("Content-Encoding"), "gzip") {
		gz, err := gzip.NewReader(resp.Body)
		if err != nil {
			return err
		}
		defer gz.Close()
		reader = gz
	}
	tmpFile, err := os.CreateTemp(filepath.Dir(targetPath), ".devctl-upd-*")
	if err != nil {
		return err
	}
	tmpName := tmpFile.Name()
	ok := false
	defer func() {
		_ = tmpFile.Close()
		if !ok {
			_ = os.Remove(tmpName)
		}
	}()
	h := sha256.New()
	if _, err := io.Copy(io.MultiWriter(tmpFile, h), reader); err != nil {
		return err
	}
	if !strings.EqualFold(hex.EncodeToString(h.Sum(nil)), wantSHA) {
		return fmt.Errorf("sha256 mismatch")
	}
	if err := tmpFile.Close(); err != nil {
		return err
	}
	_ = os.Chmod(tmpName, 0o700)
	if err := replaceRunningBinary(tmpName, targetPath); err != nil {
		return err
	}
	ok = true
	return nil
}

var (
	unixTrMu   sync.Mutex
	unixTrPath string
	unixTrInst *http.Transport
)

func sharedUnixTransport(spath string) *http.Transport {
	unixTrMu.Lock()
	defer unixTrMu.Unlock()
	if unixTrInst != nil && unixTrPath == spath {
		return unixTrInst
	}
	if unixTrInst != nil {
		unixTrInst.CloseIdleConnections()
	}
	unixTrPath = spath
	unixTrInst = &http.Transport{
		DisableCompression:  true,
		MaxIdleConns:        4,
		MaxIdleConnsPerHost: 4,
		IdleConnTimeout:     30 * time.Second,
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			var d net.Dialer
			return d.DialContext(ctx, "unix", spath)
		},
	}
	return unixTrInst
}

func newUnixPoolClient(timeout time.Duration) *http.Client {
	return &http.Client{Transport: sharedUnixTransport(sockPath()), Timeout: timeout}
}

func pingPoolDaemon(timeout time.Duration) bool {
	if _, err := os.Stat(sockPath()); err != nil {
		return false
	}
	resp, err := newUnixPoolClient(timeout).Get("http://unix/_daemon/ping")
	if err != nil {
		return false
	}
	_, _ = io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	return resp.StatusCode == http.StatusOK
}

func ensurePoolDaemon() error {
	if _, err := loadConfig(); err != nil {
		recordClientFailure("unknown", errCatConfig)
		return err
	}
	if pingPoolDaemon(1500 * time.Millisecond) {
		setInvocationPoolReused(true)
		return nil
	}
	setInvocationPoolReused(false)
	if err := os.MkdirAll(stateDir(), 0o700); err != nil {
		recordClientFailure("unknown", errCatDaemonStart)
		return err
	}
	_ = os.Chmod(stateDir(), 0o700)
	exe, err := os.Executable()
	if err != nil {
		recordClientFailure("unknown", errCatDaemonStart)
		return err
	}
	_ = os.Remove(exe + ".old")
	cmd := exec.Command(exe, "--pool-daemon")
	setDetachedDaemonAttrs(cmd)
	if err := cmd.Start(); err != nil {
		recordClientFailure("unknown", errCatDaemonStart)
		return fmt.Errorf("spawn pool daemon: %w", err)
	}
	_ = cmd.Process.Release()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if pingPoolDaemon(500 * time.Millisecond) {
			return nil
		}
		time.Sleep(25 * time.Millisecond)
	}
	recordClientFailure("unknown", errCatDaemonStart)
	return fmt.Errorf("failed to start devctl connection pool daemon")
}

func stopPoolDaemon() int {
	spath := sockPath()
	if _, err := os.Stat(spath); err == nil {
		resp, err := newUnixPoolClient(2*time.Second).Post("http://unix/_daemon/stop", "application/json", nil)
		if err == nil {
			_, _ = io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
		}
	}
	sharedUnixTransport(spath).CloseIdleConnections()
	return 0
}

func poolJSONRequest(method, path string, payload any) (int, []byte, string, error) {
	return poolJSONRequestWithOp(method, path, payload, "")
}

func poolJSONRequestWithOp(method, path string, payload any, op string) (int, []byte, string, error) {
	status, respBytes, ep, dialMS, recordTiming, err := poolJSONRequestCore(method, path, payload, op, false)
	if recordTiming {
		recordCompletedTiming(op, dialMS)
	}
	return status, respBytes, ep, err
}

func poolJSONRequestCore(method, path string, payload any, op string, deferTiming bool) (int, []byte, string, int64, bool, error) {
	if err := ensurePoolDaemon(); err != nil {
		return 0, nil, "", 0, false, err
	}
	var body io.Reader
	if payload != nil {
		raw, err := json.Marshal(payload)
		if err != nil {
			return 0, nil, "", 0, false, err
		}
		body = bytes.NewReader(raw)
	}
	req, err := http.NewRequest(method, "http://unix"+path, body)
	if err != nil {
		return 0, nil, "", 0, false, err
	}
	if payload != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	var claimed []telemetryItem
	trackTelemetry := op != "" && !isExcludedTelemetryOp(op)
	if op != "" {
		applyTelemetryHeaders(req.Header, op, false)
		if trackTelemetry {
			claimed = attachPiggybackTelemetry(req.Header)
		}
	}
	resp, err := newUnixPoolClient(60 * time.Second).Do(req)
	if err != nil {
		if trackTelemetry {
			settleTelemetryBatch(op, nil, claimed)
		}
		return 0, nil, "", 0, false, err
	}
	var dialMS int64
	var recordTiming bool
	if trackTelemetry {
		dialMS, recordTiming = settleTelemetryBatch(op, resp, claimed)
	}
	defer resp.Body.Close()
	respBytes, err := io.ReadAll(resp.Body)
	if outageErr := checkTotalOutageResp(resp); outageErr != nil {
		return 0, nil, "", dialMS, recordTiming && !deferTiming, outageErr
	}
	return resp.StatusCode, respBytes, resp.Header.Get("X-Devctl-Endpoint"), dialMS, recordTiming, err
}
