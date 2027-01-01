package main

import (
	"encoding/json"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func closedLocalURL(t *testing.T) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	addr := ln.Addr().String()
	_ = ln.Close()
	return "http://" + addr
}

func TestUpstreamClientResponseHeaderTimeoutIs15s(t *testing.T) {
	c := newUpstreamHTTPClient("http://127.0.0.1:19443")
	tr, ok := c.Transport.(*http.Transport)
	if !ok {
		t.Fatalf("expected *http.Transport, got %T", c.Transport)
	}
	if tr.ResponseHeaderTimeout != 15*time.Second {
		t.Fatalf("ResponseHeaderTimeout = %v, want 15s", tr.ResponseHeaderTimeout)
	}
	if c.Timeout != 0 {
		t.Fatalf("Client.Timeout = %v, want 0 (unbounded streaming body)", c.Timeout)
	}
}

func TestComputeHedgeDelayClampAndEnvOverride(t *testing.T) {
	t.Setenv("DEVCTL_HEDGE_DELAY_MS", "")
	if d := computeHedgeDelay(RouteCandidate{HasEWMA: false}); d != 750*time.Millisecond {
		t.Fatalf("uninitialized hedge delay = %v, want 750ms", d)
	}
	if d := computeHedgeDelay(RouteCandidate{HasEWMA: true, EWMAMS: 80}); d != 300*time.Millisecond {
		t.Fatalf("low EWMA hedge delay = %v, want 300ms floor", d)
	}
	if d := computeHedgeDelay(RouteCandidate{HasEWMA: true, EWMAMS: 450}); d != 900*time.Millisecond {
		t.Fatalf("mid EWMA hedge delay = %v, want 900ms", d)
	}
	if d := computeHedgeDelay(RouteCandidate{HasEWMA: true, EWMAMS: 950}); d != 1500*time.Millisecond {
		t.Fatalf("high EWMA hedge delay = %v, want 1500ms cap", d)
	}
	t.Setenv("DEVCTL_HEDGE_DELAY_MS", "45")
	if d := computeHedgeDelay(RouteCandidate{HasEWMA: true, EWMAMS: 500}); d != 45*time.Millisecond {
		t.Fatalf("env override hedge delay = %v, want 45ms", d)
	}
}

func TestPreOriginFailoverSwitchesOnDialAnd530ForSideEffectingCalls(t *testing.T) {
	t.Setenv("DEVCTL_STATE_DIR", t.TempDir())

	var s530Hits, liveHits atomic.Int32
	srv530 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/health" || r.URL.Path == "/healthz" {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"ok":true}`))
			return
		}
		s530Hits.Add(1)
		w.WriteHeader(530)
	}))
	defer srv530.Close()

	srvLive := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/health" || r.URL.Path == "/healthz" {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"ok":true}`))
			return
		}
		liveHits.Add(1)
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer srvLive.Close()

	deadDialURL := closedLocalURL(t)
	d := newPoolDaemon(&ClientConfig{
		URLs:  []string{deadDialURL, srv530.URL, srvLive.URL},
		Token: "tok",
	})
	defer d.closeAll()

	req := httptest.NewRequest(http.MethodPost, "http://unix/v1/write", strings.NewReader(`{"path":"a.txt","content":"hi"}`))
	req.ContentLength = int64(len(`{"path":"a.txt","content":"hi"}`))
	rec := httptest.NewRecorder()
	d.proxyUpstream(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("POST /v1/write status = %d, want 200 (body=%s)", rec.Code, rec.Body.String())
	}
	if s530Hits.Load() != 1 || liveHits.Load() != 1 {
		t.Fatalf("hits: s530=%d live=%d, want 1 and 1", s530Hits.Load(), liveHits.Load())
	}
	if ep := rec.Header().Get("X-Devctl-Endpoint"); ep != srvLive.URL {
		t.Fatalf("X-Devctl-Endpoint = %q, want %q", ep, srvLive.URL)
	}
}

func TestPostSend504AndMidFlightEOFNeverDoubleExecuteSideEffectingCalls(t *testing.T) {
	for _, mode := range []string{"504", "eof"} {
		t.Run(mode, func(t *testing.T) {
			t.Setenv("DEVCTL_STATE_DIR", t.TempDir())
			var primaryHits, secondaryHits atomic.Int32

			primary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/v1/health" || r.URL.Path == "/healthz" {
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(`{"ok":true}`))
					return
				}
				primaryHits.Add(1)
				if mode == "504" {
					w.WriteHeader(http.StatusGatewayTimeout)
					_, _ = w.Write([]byte("gateway timeout"))
					return
				}
				hj, ok := w.(http.Hijacker)
				if !ok {
					t.Error("ResponseWriter does not implement Hijacker")
					return
				}
				conn, _, err := hj.Hijack()
				if err == nil {
					_ = conn.Close()
				}
			}))
			defer primary.Close()

			secondary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/v1/health" || r.URL.Path == "/healthz" {
					w.WriteHeader(http.StatusOK)
					_, _ = w.Write([]byte(`{"ok":true}`))
					return
				}
				secondaryHits.Add(1)
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write([]byte(`{"ok":true}`))
			}))
			defer secondary.Close()

			d := newPoolDaemon(&ClientConfig{
				URLs:  []string{primary.URL, secondary.URL},
				Token: "tok",
			})
			defer d.closeAll()

			// 1st POST hits ambiguous post-send failure -> MUST NOT replay onto secondary!
			bodyStr := `{"argv":["touch","once"]}`
			req1 := httptest.NewRequest(http.MethodPost, "http://unix/v1/runs", strings.NewReader(bodyStr))
			req1.ContentLength = int64(len(bodyStr))
			rec1 := httptest.NewRecorder()
			d.proxyUpstream(rec1, req1)

			if primaryHits.Load() != 1 || secondaryHits.Load() != 0 {
				t.Fatalf("after ambiguous %s: primaryHits=%d secondaryHits=%d, want 1 and 0",
					mode, primaryHits.Load(), secondaryHits.Load())
			}
			if mode == "504" && rec1.Code != http.StatusGatewayTimeout {
				t.Fatalf("expected 504 surfaced directly, got %d", rec1.Code)
			}
			if mode == "eof" && rec1.Code != http.StatusBadGateway {
				t.Fatalf("expected 502 surfaced on post-write EOF, got %d", rec1.Code)
			}

			// Primary circuit breaker must now be open -> 2nd POST goes straight to secondary!
			req2 := httptest.NewRequest(http.MethodPost, "http://unix/v1/runs", strings.NewReader(bodyStr))
			req2.ContentLength = int64(len(bodyStr))
			rec2 := httptest.NewRecorder()
			d.proxyUpstream(rec2, req2)

			if rec2.Code != http.StatusOK {
				t.Fatalf("2nd POST status = %d, want 200", rec2.Code)
			}
			if primaryHits.Load() != 1 || secondaryHits.Load() != 1 {
				t.Fatalf("2nd POST hits: primary=%d secondary=%d, want 1 and 1", primaryHits.Load(), secondaryHits.Load())
			}
		})
	}
}

func TestHedgedReadRacesSecondaryCancelsSlowPrimaryAndNeverHedgesPOST(t *testing.T) {
	t.Setenv("DEVCTL_STATE_DIR", t.TempDir())
	t.Setenv("DEVCTL_HEDGE_DELAY_MS", "40")

	primaryCanceled := make(chan struct{}, 1)
	var primaryGETHits, secondaryGETHits, secondaryPOSTHits atomic.Int32

	primary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/health" || r.URL.Path == "/healthz" {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"ok":true}`))
			return
		}
		if r.Method == http.MethodPost {
			time.Sleep(110 * time.Millisecond)
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"ok":true}`))
			return
		}
		primaryGETHits.Add(1)
		select {
		case <-r.Context().Done():
			select {
			case primaryCanceled <- struct{}{}:
			default:
			}
			return
		case <-time.After(2 * time.Second):
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"source":"primary"}`))
		}
	}))
	defer primary.Close()

	secondary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/health" || r.URL.Path == "/healthz" {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"ok":true}`))
			return
		}
		if r.Method == http.MethodPost {
			secondaryPOSTHits.Add(1)
		} else {
			secondaryGETHits.Add(1)
		}
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"source":"secondary"}`))
	}))
	defer secondary.Close()

	d := newPoolDaemon(&ClientConfig{
		URLs:  []string{primary.URL, secondary.URL},
		Token: "tok",
	})
	defer d.closeAll()

	// 1. Slow POST (> 2.5x hedge delay) MUST NEVER fire a hedged request to secondary.
	postBody := `{"path":"x","content":"y"}`
	reqPost := httptest.NewRequest(http.MethodPost, "http://unix/v1/write", strings.NewReader(postBody))
	reqPost.ContentLength = int64(len(postBody))
	recPost := httptest.NewRecorder()
	d.proxyUpstream(recPost, reqPost)
	if recPost.Code != http.StatusOK || secondaryPOSTHits.Load() != 0 {
		t.Fatalf("POST status=%d secondaryPOSTHits=%d, want 200 and 0", recPost.Code, secondaryPOSTHits.Load())
	}

	// 2. Slow GET triggers 1 secondary hedge after 40ms, streams secondary, and cancels primary!
	t0 := time.Now()
	recGet := httptest.NewRecorder()
	d.proxyUpstream(recGet, httptest.NewRequest(http.MethodGet, "http://unix/v1/read?path=a", nil))
	elapsed := time.Since(t0)

	if recGet.Code != http.StatusOK || !strings.Contains(recGet.Body.String(), `"secondary"`) {
		t.Fatalf("GET status=%d body=%q, want secondary 200", recGet.Code, recGet.Body.String())
	}
	if elapsed > 600*time.Millisecond {
		t.Fatalf("hedged GET took %v, expected fast completion < 600ms", elapsed)
	}
	if primaryGETHits.Load() != 1 || secondaryGETHits.Load() != 1 {
		t.Fatalf("GET hits: primary=%d secondary=%d, want 1 and 1", primaryGETHits.Load(), secondaryGETHits.Load())
	}
	select {
	case <-primaryCanceled:
	case <-time.After(1 * time.Second):
		t.Fatal("expected slow primary GET branch context canceled immediately after secondary won")
	}
}

func TestDaemonHealthzProbingLegacyFallbackAndDaemonRoutesIntrospection(t *testing.T) {
	t.Setenv("DEVCTL_STATE_DIR", t.TempDir())
	t.Setenv("DEVCTL_PROBE_INTERVAL_MS", "10")

	// Primary silently turns 530 on /healthz; secondary is a legacy devd (404 on /healthz, 200 on authed /v1/health).
	var legacyHealthzHits, legacyV1HealthHits atomic.Int32
	primary530 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(530)
	}))
	defer primary530.Close()

	var legacyURL string
	legacySrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/healthz" {
			legacyHealthzHits.Add(1)
			w.WriteHeader(http.StatusNotFound)
			return
		}
		if r.URL.Path == "/v1/health" {
			if r.Header.Get("Authorization") != "Bearer secret-tok" {
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			legacyV1HealthHits.Add(1)
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"ok":true,"default_cwd":"/tmp","ingress_urls":["https://advertised.example.com/devd/","http://ignored.local"]}`))
			return
		}
		w.WriteHeader(http.StatusOK)
	}))
	defer legacySrv.Close()
	legacyURL = legacySrv.URL

	d := newPoolDaemon(&ClientConfig{
		URLs:  []string{primary530.URL, legacyURL},
		Token: "secret-tok",
	})
	defer d.closeAll()

	// Run background probe pass: primary530 degrades, legacySrv succeeds via /v1/health fallback AND merges advertised URL!
	d.probeDueRoutes(true)

	if legacyHealthzHits.Load() == 0 || legacyV1HealthHits.Load() == 0 {
		t.Fatalf("expected legacy /healthz -> /v1/health fallback, got healthz=%d v1=%d",
			legacyHealthzHits.Load(), legacyV1HealthHits.Load())
	}

	recRoutes := httptest.NewRecorder()
	d.ServeHTTP(recRoutes, httptest.NewRequest(http.MethodGet, "http://unix/_daemon/routes", nil))
	if recRoutes.Code != http.StatusOK {
		t.Fatalf("GET /_daemon/routes status = %d", recRoutes.Code)
	}
	var snap RoutesResponse
	if err := json.Unmarshal(recRoutes.Body.Bytes(), &snap); err != nil {
		t.Fatalf("unmarshal /_daemon/routes: %v", err)
	}
	if len(snap.Routes) != 3 {
		t.Fatalf("expected 3 routes (2 seed + 1 https advertised), got %+v", snap.Routes)
	}
	if snap.Routes[0].State != routeDegraded || snap.Routes[0].Active {
		t.Fatalf("expected primary530 degraded & inactive after probe, got %+v", snap.Routes[0])
	}
	if !snap.Routes[1].Active || snap.Routes[1].State != routeHealthy {
		t.Fatalf("expected legacySrv active & healthy, got %+v", snap.Routes[1])
	}
	if snap.Routes[2].URL != "https://advertised.example.com/devd" || snap.Routes[2].Source != ingressSourceAdvertised {
		t.Fatalf("expected advertised route merged, got %+v", snap.Routes[2])
	}
}

func TestCloseAllCancelsAndDrainsBackgroundUpdateCheck(t *testing.T) {
	t.Setenv("DEVCTL_STATE_DIR", t.TempDir())

	healthStarted := make(chan struct{}, 1)
	healthCanceled := make(chan struct{}, 1)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/health" {
			select {
			case healthStarted <- struct{}{}:
			default:
			}
			select {
			case <-r.Context().Done():
				select {
				case healthCanceled <- struct{}{}:
				default:
				}
			case <-time.After(2 * time.Second):
				w.WriteHeader(http.StatusOK)
			}
			return
		}
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"ok":true}`))
	}))
	defer srv.Close()

	d := newPoolDaemon(&ClientConfig{
		URLs:  []string{srv.URL},
		Token: "tok",
	})

	req := httptest.NewRequest(http.MethodPost, "http://unix/v1/write", strings.NewReader(`{"path":"a.txt","content":"hi"}`))
	req.ContentLength = int64(len(`{"path":"a.txt","content":"hi"}`))
	rec := httptest.NewRecorder()
	d.proxyUpstream(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("POST /v1/write status = %d, want 200", rec.Code)
	}

	select {
	case <-healthStarted:
	case <-time.After(1 * time.Second):
		t.Fatal("expected background /v1/health update check to start")
	}

	d.closeAll()

	select {
	case <-healthCanceled:
	case <-time.After(300 * time.Millisecond):
		t.Fatal("expected closeAll to cancel and drain in-flight background /v1/health update check")
	}
}
