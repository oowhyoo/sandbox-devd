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
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	upstreamHeaderTimeout = 15 * time.Second
	healthzProbeTimeout   = 5 * time.Second
)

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
		ResponseHeaderTimeout: envDurationMS("DEVCTL_HEADER_TIMEOUT_MS", upstreamHeaderTimeout),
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
	router         *RouteScorer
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

	bgCtx    context.Context
	bgCancel context.CancelFunc
	bgWG     sync.WaitGroup

	mu           sync.Mutex
	closed       bool
	cfgModNs     int64
	cfgSize      int64
	ingressModNs int64
	ingressSize  int64
	clients      map[string]*http.Client
	srv          *http.Server
}

func newPoolDaemon(cfg *ClientConfig) *poolDaemon {
	exe, _ := os.Executable()
	if realExe, err := filepath.EvalSymlinks(exe); err == nil {
		exe = realExe
	}
	selfSum, _, _ := sha256File(exe)
	entries := loadActiveIngressPool(cfg)
	bgCtx, bgCancel := context.WithCancel(context.Background())
	d := &poolDaemon{
		cfg:        cfg,
		router:     newRouteScorer(entries, nil),
		selfPath:   exe,
		selfSHA256: selfSum,
		bgCtx:      bgCtx,
		bgCancel:   bgCancel,
		clients:    make(map[string]*http.Client),
	}
	if info, err := os.Stat(ingressCachePath()); err == nil {
		d.ingressModNs = info.ModTime().UnixNano()
		d.ingressSize = info.Size()
	}
	d.lastClientNano.Store(time.Now().UnixNano())
	return d
}

func fileSig(path string) (int64, int64, bool) {
	info, err := os.Stat(path)
	if err != nil {
		return 0, 0, false
	}
	return info.ModTime().UnixNano(), info.Size(), true
}

func (d *poolDaemon) refreshRouterPool() {
	cfg := d.currentConfig()
	if modNs, sz, ok := fileSig(ingressCachePath()); ok {
		d.mu.Lock()
		d.ingressModNs = modNs
		d.ingressSize = sz
		d.mu.Unlock()
	}
	d.router.UpdatePool(loadActiveIngressPool(cfg))
}

func (d *poolDaemon) reloadPoolInputs() {
	cfgChanged := false
	if modNs, sz, ok := fileSig(configPath()); ok {
		d.mu.Lock()
		unchanged := d.cfgModNs == modNs && d.cfgSize == sz
		d.mu.Unlock()
		if !unchanged {
			if fresh, err := loadConfig(); err == nil {
				d.mu.Lock()
				d.cfg = fresh
				d.cfgModNs = modNs
				d.cfgSize = sz
				d.mu.Unlock()
				cfgChanged = true
			}
		}
	}
	ingModNs, ingSz, _ := fileSig(ingressCachePath())
	d.mu.Lock()
	ingChanged := d.ingressModNs != ingModNs || d.ingressSize != ingSz
	if ingChanged {
		d.ingressModNs = ingModNs
		d.ingressSize = ingSz
	}
	cfg := d.cfg
	d.mu.Unlock()
	if cfgChanged || ingChanged {
		d.router.UpdatePool(loadActiveIngressPool(cfg))
	}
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

func (d *poolDaemon) probeBaseContext() context.Context {
	if d.bgCtx != nil {
		return d.bgCtx
	}
	return context.Background()
}

func (d *poolDaemon) startBackgroundTask(fn func()) bool {
	d.mu.Lock()
	if d.closed {
		d.mu.Unlock()
		return false
	}
	d.bgWG.Add(1)
	d.mu.Unlock()
	go func() {
		defer d.bgWG.Done()
		fn()
	}()
	return true
}

func (d *poolDaemon) closeAll() {
	d.stopping.Store(true)
	d.mu.Lock()
	d.closed = true
	cancel := d.bgCancel
	d.mu.Unlock()
	if cancel != nil {
		cancel()
	}
	d.bgWG.Wait()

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
	if r.URL.Path == "/_daemon/routes" {
		d.reloadPoolInputs()
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		_ = json.NewEncoder(w).Encode(d.router.Snapshot())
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
	d.reloadPoolInputs()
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

func isHedgeableGET(r *http.Request) bool {
	if r.Method != http.MethodGet {
		return false
	}
	switch r.URL.Path {
	case "/v1/health", "/v1/read":
		return true
	default:
		return false
	}
}

func (d *poolDaemon) proxyUpstream(w http.ResponseWriter, r *http.Request) {
	body, err := readReplayBody(r)
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadGateway)
		return
	}
	cands := d.router.RankCandidates()
	if len(cands) == 0 {
		d.writeTotalOutage(w, errCatConfig)
		return
	}
	if r.Method == http.MethodGet {
		if isHedgeableGET(r) && len(cands) >= 2 && cands[0].State != routeOpen && cands[1].State != routeOpen {
			d.forwardHedgedGET(w, r, cands)
			return
		}
		d.forwardSequentialGET(w, r, cands, 0, "")
		return
	}
	if !body.replayable && len(cands) > 1 {
		cands = cands[:1]
	}
	d.forwardSideEffecting(w, r, cands, body)
}

func (d *poolDaemon) buildUpstreamRequest(ctx context.Context, r *http.Request, baseURL string, body replayBody, retries int) (*http.Request, error) {
	reader, contentLen, gzipped, err := body.openForAttempt(r.Body)
	if err != nil {
		return nil, err
	}
	upReq, err := http.NewRequestWithContext(ctx, r.Method, baseURL+r.URL.RequestURI(), reader)
	if err != nil {
		if rc, ok := reader.(io.Closer); ok && reader != r.Body {
			_ = rc.Close()
		}
		return nil, err
	}
	copyRequestHeaders(upReq.Header, r.Header, d.currentConfig().Token)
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
	if d.stopping.Load() || status != http.StatusOK || reqPath == "/v1/health" || reqPath == "/v1/client" {
		return
	}
	now := time.Now().UnixNano()
	prev := d.lastUpdChkNano.Load()
	if prev != 0 && time.Duration(now-prev) < updateCheckInterval {
		return
	}
	if d.lastUpdChkNano.CompareAndSwap(prev, now) {
		d.startBackgroundTask(func() {
			d.probeAuthenticatedV1Health(baseURL, true)
		})
	}
}

func (d *poolDaemon) backgroundLoop(stopCh <-chan struct{}) {
	tickDur := envDurationMS("DEVCTL_KEEPALIVE_MS", keepaliveInterval)
	ticker := time.NewTicker(tickDur)
	defer ticker.Stop()
	for {
		select {
		case <-stopCh:
			return
		case <-ticker.C:
			d.onKeepaliveTick(tickDur)
		}
	}
}

func (d *poolDaemon) onKeepaliveTick(tickDur time.Duration) {
	idleFor := time.Since(time.Unix(0, d.lastClientNano.Load()))
	if idleFor > idleTimeout && d.activeReqs.Load() == 0 {
		d.closeServer()
		return
	}
	d.reloadPoolInputs()
	wireAge := time.Since(time.Unix(0, d.lastWireNano.Load()))
	activeWireIdle := wireAge >= max(time.Duration(0), tickDur-time.Second)
	d.probeDueRoutes(activeWireIdle)
}

func (d *poolDaemon) probeDueRoutes(activeWireIdle bool) {
	for _, baseURL := range d.router.DueProbes(activeWireIdle) {
		d.probeSingleRoute(baseURL)
	}
}

func (d *poolDaemon) probeSingleRoute(baseURL string) {
	ctx, cancel := context.WithTimeout(d.probeBaseContext(), healthzProbeTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, baseURL+"/healthz", nil)
	if err != nil {
		return
	}
	req.Header.Set("User-Agent", userAgent)
	t0 := time.Now()
	resp, err := d.clientFor(baseURL).Do(req)
	headerDur := time.Since(t0)
	if err != nil {
		d.dropClient(baseURL)
		d.router.RecordProbeFailure(baseURL, 0)
		return
	}
	_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 4096))
	_ = resp.Body.Close()
	if resp.StatusCode == http.StatusOK {
		d.lastWireNano.Store(time.Now().UnixNano())
		d.router.RecordProbeSuccess(baseURL, http.StatusOK, headerDur)
		return
	}
	if resp.StatusCode == http.StatusNotFound || resp.StatusCode == http.StatusUnauthorized {
		d.probeAuthenticatedV1Health(baseURL, false)
		return
	}
	d.router.RecordProbeFailure(baseURL, resp.StatusCode)
}

func (d *poolDaemon) probeAuthenticatedV1Health(baseURL string, checkUpdateOnly bool) {
	timeout := healthzProbeTimeout
	if checkUpdateOnly {
		timeout = 8 * time.Second
	}
	ctx, cancel := context.WithTimeout(d.probeBaseContext(), timeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, baseURL+"/v1/health?"+clientTargetQuery(), nil)
	if err != nil {
		return
	}
	copyRequestHeaders(req.Header, nil, d.currentConfig().Token)
	t0 := time.Now()
	resp, err := d.clientFor(baseURL).Do(req)
	headerDur := time.Since(t0)
	if err != nil {
		d.dropClient(baseURL)
		if !checkUpdateOnly {
			d.router.RecordProbeFailure(baseURL, 0)
		}
		return
	}
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 64*1024))
	_ = resp.Body.Close()
	d.lastWireNano.Store(time.Now().UnixNano())
	if resp.StatusCode != http.StatusOK {
		if !checkUpdateOnly {
			d.router.RecordProbeFailure(baseURL, resp.StatusCode)
		}
		return
	}
	if !checkUpdateOnly {
		d.router.RecordProbeSuccess(baseURL, http.StatusOK, headerDur)
	}
	if _, updated := ingestHealthAdvertisedIngress(raw); updated {
		d.refreshRouterPool()
	}
	var doc struct {
		DefaultCWD   string `json:"default_cwd"`
		ClientSHA256 string `json:"client_sha256"`
	}
	if json.Unmarshal(raw, &doc) != nil {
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
