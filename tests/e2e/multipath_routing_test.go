package e2e_test

import (
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/http/httputil"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func closedE2EPortURL(t *testing.T) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	addr := ln.Addr().String()
	_ = ln.Close()
	return "http://" + addr
}

func TestRouteScorerActiveHealthzProbeAvoids530AndRecoversHalfOpen(t *testing.T) {
	bin := buildDevdBinary(t)
	srvDir := t.TempDir()
	liveDevdURL, tok := initServerWithRoot(t, bin, srvDir)
	parsedDevd, _ := url.Parse(liveDevdURL)
	proxy := httputil.NewSingleHostReverseProxy(parsedDevd)

	var edgeAHealthy atomic.Bool
	edgeAHealthy.Store(true)
	var edgeARunHits atomic.Int32
	edgeA := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/runs" {
			edgeARunHits.Add(1)
		}
		if !edgeAHealthy.Load() {
			w.WriteHeader(530)
			return
		}
		proxy.ServeHTTP(w, r)
	}))
	defer edgeA.Close()

	edgeB := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		proxy.ServeHTTP(w, r)
	}))
	defer edgeB.Close()

	env := setupMultiFailoverEnv(t, edgeA.URL, []string{edgeB.URL}, liveDevdURL, tok)
	env.extraEnv = []string{
		"DEVCTL_NO_SELF_UPDATE=1",
		"DEVCTL_KEEPALIVE_MS=60",
		"DEVCTL_PROBE_INTERVAL_MS=60",
		"DEVCTL_BREAKER_BASE_MS=180",
	}

	// Warm poolDaemon on healthy edgeA.
	out1 := env.mustRun(t, "status")
	if !strings.Contains(out1, "endpoint="+edgeA.URL) {
		t.Fatalf("expected initial active endpoint edgeA, got: %s", out1)
	}

	// Flip edgeA to silent 530 while idle; background /healthz probing detects 530 before next user command!
	edgeAHealthy.Store(false)
	deadline := time.Now().Add(2 * time.Second)
	switched := false
	for time.Now().Before(deadline) {
		routesOut := env.mustRun(t, "status", "--routes")
		if strings.Contains(routesOut, "endpoint="+edgeB.URL) {
			switched = true
			break
		}
		time.Sleep(50 * time.Millisecond)
	}
	if !switched {
		t.Fatal("expected background /healthz probing to switch active route to edgeB")
	}

	beforeRuns := edgeARunHits.Load()
	code, stdOut, stdErr := env.runSplit("--cwd", srvDir, "--", "echo", "zero-stall")
	if code != 0 || stdOut != "zero-stall\n" || stdErr != "" {
		t.Fatalf("run after probe switch: code=%d stdout=%q stderr=%q", code, stdOut, stdErr)
	}
	if edgeARunHits.Load() != beforeRuns {
		t.Fatalf("expected edgeA skipped completely on run (hits=%d, before=%d)", edgeARunHits.Load(), beforeRuns)
	}

	// Restore edgeA; background /healthz probing transitions open -> half_open -> healthy.
	edgeAHealthy.Store(true)
	recoveredHealthy := false
	deadline = time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		routesOut := env.mustRun(t, "status", "--routes")
		for _, line := range strings.Split(routesOut, "\n") {
			if strings.Contains(line, edgeA.URL) && strings.Contains(line, "healthy") {
				recoveredHealthy = true
				break
			}
		}
		if recoveredHealthy {
			break
		}
		time.Sleep(60 * time.Millisecond)
	}
	if !recoveredHealthy {
		t.Fatalf("expected edgeA circuit breaker to recover to healthy via /healthz probe:\n%s", env.mustRun(t, "status", "--routes"))
	}
}

func TestPreOriginFailoverZeroDoubleExecuteOnPostSend504AndEOF(t *testing.T) {
	bin := buildDevdBinary(t)
	srvDir := t.TempDir()
	liveDevdURL, tok := initServerWithRoot(t, bin, srvDir)
	parsedDevd, _ := url.Parse(liveDevdURL)
	originProxy := httputil.NewSingleHostReverseProxy(parsedDevd)

	for _, faultMode := range []string{"504", "eof", "hung_headers"} {
		t.Run(faultMode, func(t *testing.T) {
			var injectFault atomic.Bool
			injectFault.Store(true)
			var secondaryHits atomic.Int32

			// Faulty primary executes the real mutation on devd, then fails post-send with 504 or mid-flight EOF!
			primaryEdge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if !injectFault.Load() || r.Method == http.MethodGet {
					originProxy.ServeHTTP(w, r)
					return
				}
				// Forward real request to devd so side effect executes once on origin, then inject post-send fault!
				upReq, _ := http.NewRequestWithContext(r.Context(), r.Method, liveDevdURL+r.URL.RequestURI(), r.Body)
				upReq.Header = r.Header.Clone()
				if resp, err := http.DefaultClient.Do(upReq); err == nil {
					_, _ = io.Copy(io.Discard, resp.Body)
					_ = resp.Body.Close()
				}
				if faultMode == "504" {
					w.WriteHeader(http.StatusGatewayTimeout)
					_, _ = w.Write([]byte("upstream gateway timeout"))
					return
				}
				if faultMode == "hung_headers" {
					select {
					case <-r.Context().Done():
					case <-time.After(1 * time.Second):
					}
					return
				}
				if hj, ok := w.(http.Hijacker); ok {
					if conn, _, err := hj.Hijack(); err == nil {
						_ = conn.Close()
					}
				}
			}))
			defer primaryEdge.Close()

			secondaryEdge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				secondaryHits.Add(1)
				originProxy.ServeHTTP(w, r)
			}))
			defer secondaryEdge.Close()

			env := setupMultiFailoverEnv(t, primaryEdge.URL, []string{secondaryEdge.URL}, liveDevdURL, tok)
			env.extraEnv = []string{"DEVCTL_NO_SELF_UPDATE=1", "DEVCTL_HEADER_TIMEOUT_MS=150"}

			// 1. POST /v1/runs side-effecting command appends a token to counterFile.
			counterFile := filepath.Join(srvDir, "counter-"+faultMode+".txt")
			code, _, stdErr := env.runSplit("--cwd", srvDir, "printf 'hit\\n' >> "+filepath.Base(counterFile))
			if code == 0 {
				t.Fatalf("expected non-zero exit on ambiguous post-send %s", faultMode)
			}
			if faultMode == "504" && !strings.Contains(stdErr, "504") {
				t.Fatalf("expected HTTP 504 surfaced directly, got stderr=%q", stdErr)
			}
			if secondaryHits.Load() != 0 {
				t.Fatalf("expected ZERO failover replay onto secondary after post-send %s, got %d hits", faultMode, secondaryHits.Load())
			}
			gotBytes, err := os.ReadFile(counterFile)
			if err != nil || string(gotBytes) != "hit\n" {
				t.Fatalf("expected side effect executed EXACTLY ONCE on origin, got %q (err=%v)", string(gotBytes), err)
			}

			// 2. Primary circuit breaker tripped open -> subsequent write_file and edit_file route silently via secondary!
			noteFile := filepath.Join(srvDir, "note-"+faultMode+".txt")
			codeW, _, errW := env.runSplit("write_file", noteFile, "--overwrite", "--content", "alpha\n")
			if codeW != 0 || errW != "" {
				t.Fatalf("subsequent write_file failed: code=%d err=%q", codeW, errW)
			}
			codeE, _, errE := env.runSplit("edit_file", noteFile, "--target", "alpha", "--replacement", "beta")
			if codeE != 0 || errE != "" {
				t.Fatalf("subsequent edit_file failed: code=%d err=%q", codeE, errE)
			}
			edited, _ := os.ReadFile(noteFile)
			if string(edited) != "beta\n" || secondaryHits.Load() < 2 {
				t.Fatalf("expected write_file+edit_file routed via secondary, content=%q secondaryHits=%d", string(edited), secondaryHits.Load())
			}
		})
	}
}

func TestHedgedReadRacesHungPrimaryHeaderCancelsLoserAndStaysSilent(t *testing.T) {
	bin := buildDevdBinary(t)
	srvDir := t.TempDir()
	liveDevdURL, tok := initServerWithRoot(t, bin, srvDir)
	parsedDevd, _ := url.Parse(liveDevdURL)
	originProxy := httputil.NewSingleHostReverseProxy(parsedDevd)

	targetFile := filepath.Join(srvDir, "hedged.txt")
	if err := os.WriteFile(targetFile, []byte("hedged-read-payload\n"), 0o600); err != nil {
		t.Fatalf("write target: %v", err)
	}

	canceledCh := make(chan struct{}, 1)
	slowPrimary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/read" {
			select {
			case <-r.Context().Done():
				select {
				case canceledCh <- struct{}{}:
				default:
				}
				return
			case <-time.After(4 * time.Second):
			}
		}
		originProxy.ServeHTTP(w, r)
	}))
	defer slowPrimary.Close()

	fastSecondary := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		originProxy.ServeHTTP(w, r)
	}))
	defer fastSecondary.Close()

	env := setupMultiFailoverEnv(t, slowPrimary.URL, []string{fastSecondary.URL}, liveDevdURL, tok)
	env.extraEnv = []string{"DEVCTL_NO_SELF_UPDATE=1", "DEVCTL_HEDGE_DELAY_MS=60"}

	t0 := time.Now()
	code, stdOut, stdErr := env.runSplit("read_file", targetFile, "-N")
	elapsed := time.Since(t0)

	if code != 0 || stdErr != "" || !strings.Contains(stdOut, "hedged-read-payload") {
		t.Fatalf("hedged read_file: code=%d stdout=%q stderr=%q", code, stdOut, stdErr)
	}
	if elapsed > 1500*time.Millisecond {
		t.Fatalf("hedged read_file took %v, expected fast secondary win < 1.5s", elapsed)
	}
	select {
	case <-canceledCh:
	case <-time.After(1500 * time.Millisecond):
		t.Fatal("expected hung primary GET request canceled immediately after secondary won")
	}
}

func TestPreOriginTotalOutageSingleLineTelemetryAndStatusRoutesOptIn(t *testing.T) {
	bin := buildDevdBinary(t)
	srvDir := t.TempDir()
	auditFile := filepath.Join(t.TempDir(), "audit-outage.jsonl")
	t.Setenv("DEVD_AUDIT_LOG", auditFile)
	liveDevdURL, tok := initServerWithRoot(t, bin, srvDir)
	parsedDevd, _ := url.Parse(liveDevdURL)
	originProxy := httputil.NewSingleHostReverseProxy(parsedDevd)

	var edge2Healthy atomic.Bool
	edge2 := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !edge2Healthy.Load() {
			w.WriteHeader(530)
			return
		}
		originProxy.ServeHTTP(w, r)
	}))
	defer edge2.Close()

	dead1URL := closedE2EPortURL(t)
	env := setupMultiFailoverEnv(t, dead1URL, []string{edge2.URL}, liveDevdURL, tok)
	env.extraEnv = []string{"DEVCTL_NO_SELF_UPDATE=1", "XDG_CACHE_HOME=" + filepath.Join(env.workDir, "xdg")}

	// 1. Total outage across both paths emits single concise stderr line and exits 1.
	code, stdOut, stdErr := env.runSplit("--cwd", srvDir, "--", "echo", "down")
	wantLine := "devctl: unreachable across 2 paths (last: network)"
	if code != 1 || stdOut != "" || strings.TrimSpace(stdErr) != wantLine {
		t.Fatalf("total outage: code=%d stdout=%q stderr=%q, want (1, \"\", %q)", code, stdOut, stdErr, wantLine)
	}

	// 2. Operator opt-in status --routes prints route table even during outage and exits 1.
	rCode, rOut, rErr := env.runSplit("status", "--routes")
	if rCode != 1 || strings.TrimSpace(rErr) != wantLine {
		t.Fatalf("status --routes during outage: code=%d stderr=%q", rCode, rErr)
	}
	if !strings.Contains(rOut, dead1URL) || !strings.Contains(rOut, edge2.URL) || !strings.Contains(rOut, "COOLDOWN_MS") {
		t.Fatalf("expected route table on stdout during outage, got:\n%s", rOut)
	}

	// 3. Edge2 recovers: normal call succeeds silently and piggybacks buffered Unreachable Failure telemetry to devd!
	edge2Healthy.Store(true)
	okCode, okOut, okErr := env.runSplit("--cwd", srvDir, "--", "echo", "recovered")
	if okCode != 0 || okOut != "recovered\n" || okErr != "" {
		t.Fatalf("recovered run: code=%d stdout=%q stderr=%q", okCode, okOut, okErr)
	}

	// Default devctl status remains single-line unchanged; status --routes prints health + table and exits 0.
	defCode, defOut, defErr := env.runSplit("status")
	if defCode != 0 || defErr != "" || strings.Count(strings.TrimSpace(defOut), "\n") != 0 {
		t.Fatalf("default status must stay single-line: code=%d out=%q err=%q", defCode, defOut, defErr)
	}
	optCode, optOut, optErr := env.runSplit("status", "--routes")
	if optCode != 0 || optErr != "" || !strings.Contains(optOut, "ok=true") || !strings.Contains(optOut, "EWMA_MS") {
		t.Fatalf("status --routes healthy: code=%d out=%q err=%q", optCode, optOut, optErr)
	}

	rawAudit, err := os.ReadFile(auditFile)
	if err != nil || !strings.Contains(string(rawAudit), `"client_failure"`) {
		t.Fatalf("expected piggybacked unreachable failure recorded in audit.jsonl, got:\n%s", string(rawAudit))
	}
}
