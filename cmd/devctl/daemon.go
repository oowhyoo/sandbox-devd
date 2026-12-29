package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptrace"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

func isFailoverStatus(code int) bool {
	switch code {
	case 502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 530:
		return true
	default:
		return false
	}
}

func buildTLSConfig() *tls.Config {
	cfg := &tls.Config{MinVersion: tls.VersionTLS12}
	for _, c := range []string{os.Getenv("SSL_CERT_FILE"), "/etc/ssl/certs/ca-certificates.crt"} {
		if c == "" {
			continue
		}
		pemBytes, err := os.ReadFile(c)
		if err != nil {
			continue
		}
		pool := x509.NewCertPool()
		if pool.AppendCertsFromPEM(pemBytes) {
			cfg.RootCAs = pool
			return cfg
		}
	}
	return cfg
}

func dialUpstream(ctx context.Context, dialer *net.Dialer, preferV4 bool, network, addr string) (net.Conn, error) {
	if preferV4 && network == "tcp" {
		if conn, err := dialer.DialContext(ctx, "tcp4", addr); err == nil {
			return conn, nil
		}
	}
	return dialer.DialContext(ctx, network, addr)
}

func newUpstreamHTTPClient(baseURL string) *http.Client {
	dialer := &net.Dialer{Timeout: 5 * time.Second, KeepAlive: 15 * time.Second}
	forceV4 := !strings.Contains(baseURL, "[::1]")
	tr := &http.Transport{
		ForceAttemptHTTP2:     false,
		TLSNextProto:          make(map[string]func(string, *tls.Conn) http.RoundTripper),
		DisableCompression:    true,
		MaxIdleConns:          8,
		MaxIdleConnsPerHost:   4,
		IdleConnTimeout:       90 * time.Second,
		TLSHandshakeTimeout:   8 * time.Second,
		ResponseHeaderTimeout: 60 * time.Second,
		DialContext: func(ctx context.Context, network, addr string) (net.Conn, error) {
			return dialUpstream(ctx, dialer, forceV4, network, addr)
		},
	}
	if strings.HasPrefix(baseURL, "https://") {
		tr.TLSClientConfig = buildTLSConfig()
	}
	return &http.Client{Transport: tr}
}

type poolDaemon struct {
	cfg            *ClientConfig
	lastClientNano atomic.Int64
	lastWireNano   atomic.Int64
	lastUpdChkNano atomic.Int64
	activeReqs     atomic.Int32
	updating       atomic.Bool
	needRestart    atomic.Bool
	stopping       atomic.Bool
	sockUnlinked   atomic.Bool
	sockFile       string
	sockInfo       os.FileInfo
	selfPath       string
	selfSHA256     string

	mu       sync.Mutex
	cfgModNs int64
	cfgSize  int64
	clients  map[string]*http.Client
	srv      *http.Server
}

func newPoolDaemon(cfg *ClientConfig) *poolDaemon {
	exe, _ := os.Executable()
	if realExe, err := filepath.EvalSymlinks(exe); err == nil {
		exe = realExe
	}
	selfSum, _, _ := sha256File(exe)
	d := &poolDaemon{
		cfg:        cfg,
		selfPath:   exe,
		selfSHA256: selfSum,
		clients:    make(map[string]*http.Client),
	}
	d.lastClientNano.Store(time.Now().UnixNano())
	return d
}

func (d *poolDaemon) reloadConfigIfChanged() {
	info, err := os.Stat(configPath())
	if err != nil {
		return
	}
	modNs, sz := info.ModTime().UnixNano(), info.Size()
	d.mu.Lock()
	unchanged := d.cfgModNs == modNs && d.cfgSize == sz
	d.mu.Unlock()
	if unchanged {
		return
	}
	fresh, err := loadConfig()
	if err != nil {
		return
	}
	d.mu.Lock()
	d.cfg = fresh
	d.cfgModNs = modNs
	d.cfgSize = sz
	d.mu.Unlock()
}

func (d *poolDaemon) currentConfig() *ClientConfig {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.cfg
}

func (d *poolDaemon) clientFor(baseURL string) *http.Client {
	d.mu.Lock()
	defer d.mu.Unlock()
	c, ok := d.clients[baseURL]
	if !ok {
		c = newUpstreamHTTPClient(baseURL)
		d.clients[baseURL] = c
	}
	return c
}

func (d *poolDaemon) dropClient(baseURL string) {
	d.mu.Lock()
	c := d.clients[baseURL]
	delete(d.clients, baseURL)
	d.mu.Unlock()
	if c != nil {
		c.CloseIdleConnections()
	}
}

func (d *poolDaemon) closeAll() {
	d.mu.Lock()
	list := make([]*http.Client, 0, len(d.clients))
	for _, c := range d.clients {
		list = append(list, c)
	}
	d.clients = make(map[string]*http.Client)
	d.mu.Unlock()
	for _, c := range list {
		c.CloseIdleConnections()
	}
}

type attemptSlot struct {
	baseURL string
	hasAlt  bool
}

func (d *poolDaemon) buildAttemptPlan(replayable bool) []attemptSlot {
	eps := orderedEndpoints(d.currentConfig())
	if !replayable {
		return []attemptSlot{{baseURL: eps[0], hasAlt: false}}
	}
	raw := make([]string, 0, len(eps)+1)
	raw = append(raw, eps[0], eps[0])
	raw = append(raw, eps[1:]...)
	plan := make([]attemptSlot, len(raw))
	for i, u := range raw {
		plan[i] = attemptSlot{baseURL: u, hasAlt: hasDifferentAfter(raw[i+1:], u)}
	}
	return plan
}

func hasDifferentAfter(rest []string, cur string) bool {
	for _, u := range rest {
		if u != cur {
			return true
		}
	}
	return false
}

func (d *poolDaemon) promoteNextFallback(failedURL string) {
	cfg := d.currentConfig()
	if len(cfg.URLs) <= 1 {
		return
	}
	for i, u := range cfg.URLs {
		if u == failedURL {
			recordActiveEndpoint(cfg, cfg.URLs[(i+1)%len(cfg.URLs)])
			return
		}
	}
	recordActiveEndpoint(cfg, cfg.URLs[0])
}

func (d *poolDaemon) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path == "/_daemon/ping" {
		if d.stopping.Load() {
			http.Error(w, "stopping", http.StatusServiceUnavailable)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"ok":true}`))
		return
	}
	if r.URL.Path == "/_daemon/stop" {
		d.stopping.Store(true)
		d.unlinkOwnSocket()
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"ok":true}`))
		go func() {
			time.Sleep(5 * time.Millisecond)
			d.closeServer()
		}()
		return
	}
	d.activeReqs.Add(1)
	defer d.onRequestDone()
	d.lastClientNano.Store(time.Now().UnixNano())
	d.reloadConfigIfChanged()
	d.proxyUpstream(w, r)
}

func (d *poolDaemon) unlinkOwnSocket() {
	if !d.sockUnlinked.CompareAndSwap(false, true) || d.sockFile == "" {
		return
	}
	if curInfo, err := os.Stat(d.sockFile); err == nil && (d.sockInfo == nil || os.SameFile(d.sockInfo, curInfo)) {
		_ = os.Remove(d.sockFile)
	}
}

func (d *poolDaemon) closeServer() {
	d.stopping.Store(true)
	d.unlinkOwnSocket()
	if d.srv != nil {
		_ = d.srv.Close()
	}
}

func (d *poolDaemon) onRequestDone() {
	if d.activeReqs.Add(-1) == 0 && d.needRestart.Load() {
		go d.closeServer()
	}
}

func (d *poolDaemon) proxyUpstream(w http.ResponseWriter, r *http.Request) {
	body, err := readReplayBody(r)
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadGateway)
		return
	}
	var lastErr error
	for idx, slot := range d.buildAttemptPlan(body.replayable) {
		done, err := d.tryForwardOnce(w, r, slot, body, idx)
		if done {
			return
		}
		if err != nil {
			lastErr = err
		}
	}
	msg := "connection failed across configured endpoints"
	if lastErr != nil {
		msg = lastErr.Error()
		w.Header().Set(hdrErrCat, classifyFailureErr(lastErr))
	}
	http.Error(w, msg, http.StatusBadGateway)
}

func buildUpstreamRequest(r *http.Request, baseURL, token string, body replayBody, retries int) (*http.Request, error) {
	reader, contentLen, gzipped, err := body.openForAttempt(r.Body)
	if err != nil {
		return nil, err
	}
	upReq, err := http.NewRequestWithContext(r.Context(), r.Method, baseURL+r.URL.RequestURI(), reader)
	if err != nil {
		if rc, ok := reader.(io.Closer); ok && reader != r.Body {
			_ = rc.Close()
		}
		return nil, err
	}
	copyRequestHeaders(upReq.Header, r.Header, token)
	if rawMeta := upReq.Header.Get(hdrTelemetryMeta); rawMeta != "" {
		upReq.Header.Set(hdrTelemetryMeta, enrichTelemetryMeta(rawMeta, baseURL, retries))
	}
	if gzipped {
		upReq.Header.Set("Content-Encoding", "gzip")
		upReq.ContentLength = -1
	} else if contentLen >= 0 {
		upReq.ContentLength = contentLen
	} else if r.ContentLength > 0 {
		upReq.ContentLength = r.ContentLength
	}
	return upReq, nil
}

func attachDialTrace(req *http.Request) (*http.Request, func() int64) {
	var mu sync.Mutex
	var start time.Time
	var dialMS int64
	reused := false
	trace := &httptrace.ClientTrace{
		ConnectStart: func(_, _ string) {
			mu.Lock()
			start = time.Now()
			mu.Unlock()
		},
		ConnectDone: func(_, _ string, err error) {
			mu.Lock()
			if err == nil && !start.IsZero() {
				dialMS = max(int64(0), time.Since(start).Milliseconds())
			}
			mu.Unlock()
		},
		GotConn: func(info httptrace.GotConnInfo) {
			mu.Lock()
			reused = info.Reused
			mu.Unlock()
		},
	}
	return req.WithContext(httptrace.WithClientTrace(req.Context(), trace)), func() int64 {
		mu.Lock()
		defer mu.Unlock()
		if reused {
			return 0
		}
		return dialMS
	}
}

func (d *poolDaemon) tryForwardOnce(w http.ResponseWriter, r *http.Request, slot attemptSlot, body replayBody, retries int) (bool, error) {
	upReq, err := buildUpstreamRequest(r, slot.baseURL, d.currentConfig().Token, body, retries)
	if err != nil {
		return false, err
	}
	upReq, getDialMS := attachDialTrace(upReq)
	resp, err := d.clientFor(slot.baseURL).Do(upReq)
	if err != nil {
		if errors.Is(r.Context().Err(), context.Canceled) {
			return true, nil
		}
		d.dropClient(slot.baseURL)
		if !body.replayable {
			d.promoteNextFallback(slot.baseURL)
		}
		return false, err
	}
	defer resp.Body.Close()
	d.lastWireNano.Store(time.Now().UnixNano())
	if isFailoverStatus(resp.StatusCode) {
		if slot.hasAlt {
			_, _ = io.Copy(io.Discard, resp.Body)
			return false, nil
		}
		d.promoteNextFallback(slot.baseURL)
	} else {
		recordActiveEndpoint(d.currentConfig(), slot.baseURL)
	}
	w.Header().Set(hdrDialMS, strconv.FormatInt(getDialMS(), 10))
	d.streamResponseBack(w, resp, slot.baseURL)
	d.maybeScheduleUpdateCheck(r.URL.Path, resp.StatusCode, slot.baseURL)
	return true, nil
}

var hopByHopHeaders = map[string]bool{
	"Connection": true, "Keep-Alive": true, "Proxy-Authenticate": true,
	"Proxy-Authorization": true, "Te": true, "Trailers": true,
	"Transfer-Encoding": true, "Upgrade": true,
}

func copyNonHopHeaders(dst, src http.Header) {
	for k, vals := range src {
		if hopByHopHeaders[http.CanonicalHeaderKey(k)] {
			continue
		}
		for _, v := range vals {
			dst.Add(k, v)
		}
	}
}

func (d *poolDaemon) streamResponseBack(w http.ResponseWriter, resp *http.Response, endpoint string) {
	copyNonHopHeaders(w.Header(), resp.Header)
	w.Header().Set("X-Devctl-Endpoint", endpoint)
	w.WriteHeader(resp.StatusCode)
	fl, _ := w.(http.Flusher)
	buf := make([]byte, 16*1024)
	for {
		n, err := resp.Body.Read(buf)
		if n > 0 {
			d.lastWireNano.Store(time.Now().UnixNano())
			if _, werr := w.Write(buf[:n]); werr != nil {
				return
			}
			if fl != nil {
				fl.Flush()
			}
		}
		if err != nil {
			if !errors.Is(err, io.EOF) {
				panic(http.ErrAbortHandler)
			}
			return
		}
	}
}

func (d *poolDaemon) maybeScheduleUpdateCheck(reqPath string, status int, baseURL string) {
	if status != http.StatusOK || reqPath == "/v1/health" || reqPath == "/v1/client" {
		return
	}
	now := time.Now().UnixNano()
	prev := d.lastUpdChkNano.Load()
	if prev != 0 && time.Duration(now-prev) < updateCheckInterval {
		return
	}
	if d.lastUpdChkNano.CompareAndSwap(prev, now) {
		go d.probeKeepaliveAndUpdate(baseURL, true)
	}
}

func (d *poolDaemon) backgroundLoop(stopCh <-chan struct{}) {
	ticker := time.NewTicker(keepaliveInterval)
	defer ticker.Stop()
	for {
		select {
		case <-stopCh:
			return
		case <-ticker.C:
			d.onKeepaliveTick()
		}
	}
}

func (d *poolDaemon) onKeepaliveTick() {
	idleFor := time.Since(time.Unix(0, d.lastClientNano.Load()))
	if idleFor > idleTimeout && d.activeReqs.Load() == 0 {
		d.closeServer()
		return
	}
	wireAge := time.Since(time.Unix(0, d.lastWireNano.Load()))
	if wireAge >= keepaliveInterval-time.Second {
		eps := orderedEndpoints(d.currentConfig())
		d.probeKeepaliveAndUpdate(eps[0], false)
	}
}

func (d *poolDaemon) probeKeepaliveAndUpdate(baseURL string, checkUpdateOnly bool) {
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, baseURL+"/v1/health?"+clientTargetQuery(), nil)
	if err != nil {
		return
	}
	copyRequestHeaders(req.Header, nil, d.currentConfig().Token)
	resp, err := d.clientFor(baseURL).Do(req)
	if err != nil {
		if !checkUpdateOnly {
			d.dropClient(baseURL)
		}
		return
	}
	defer resp.Body.Close()
	d.lastWireNano.Store(time.Now().UnixNano())
	if resp.StatusCode != http.StatusOK {
		return
	}
	var doc struct {
		DefaultCWD   string `json:"default_cwd"`
		ClientSHA256 string `json:"client_sha256"`
	}
	if json.NewDecoder(resp.Body).Decode(&doc) != nil {
		return
	}
	saveRemoteHome(doc.DefaultCWD)
	d.lastUpdChkNano.Store(time.Now().UnixNano())
	d.maybeSelfUpdate(baseURL, doc.ClientSHA256)
}

func runPoolDaemon() int {
	cfg, err := loadConfig()
	if err != nil {
		return 1
	}
	sdir := stateDir()
	if os.MkdirAll(sdir, 0o700) != nil {
		return 1
	}
	_ = os.Chmod(sdir, 0o700)
	spath := sockPath()
	_ = os.Remove(spath)
	ln, err := net.Listen("unix", spath)
	if err != nil {
		return 1
	}
	if ul, ok := ln.(*net.UnixListener); ok {
		ul.SetUnlinkOnClose(false)
	}
	_ = os.Chmod(spath, 0o600)
	mySockInfo, _ := os.Stat(spath)
	daemon := newPoolDaemon(cfg)
	daemon.sockFile = spath
	daemon.sockInfo = mySockInfo
	srv := &http.Server{Handler: daemon, ReadHeaderTimeout: 10 * time.Second, IdleTimeout: 60 * time.Second}
	daemon.srv = srv
	stopCh := make(chan struct{})
	go daemon.backgroundLoop(stopCh)
	_ = srv.Serve(ln)
	close(stopCh)
	daemon.closeAll()
	return 0
}
