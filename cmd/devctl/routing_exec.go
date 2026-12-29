package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/http/httptrace"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

const (
	hdrOutagePaths    = "X-Devctl-Outage-Paths"
	defaultHedgeDelay = 750 * time.Millisecond
	minHedgeDelay     = 300 * time.Millisecond
	maxHedgeDelay     = 1500 * time.Millisecond
)

type totalOutageError struct {
	line string
}

func (e totalOutageError) Error() string {
	return e.line
}

func formatTotalOutageLine(paths int, errCat string) string {
	if paths < 1 {
		paths = 1
	}
	return fmt.Sprintf("devctl: unreachable across %d paths (last: %s)", paths, sanitizeErrCat(errCat))
}

func checkTotalOutageResp(resp *http.Response) error {
	if resp == nil {
		return nil
	}
	raw := strings.TrimSpace(resp.Header.Get(hdrOutagePaths))
	if raw == "" {
		return nil
	}
	n, err := strconv.Atoi(raw)
	if err != nil || n < 1 {
		n = 1
	}
	return totalOutageError{line: formatTotalOutageLine(n, errCatFromResponse(resp))}
}

func writeCLIError(prefix string, err error) int {
	var oe totalOutageError
	if errors.As(err, &oe) {
		fmt.Fprintln(os.Stderr, oe.Error())
		return 1
	}
	fmt.Fprintf(os.Stderr, "%s: %v\n", prefix, err)
	return 1
}

func isPreOriginStatus(code int) bool {
	switch code {
	case 521, 522, 523, 525, 526, 530:
		return true
	default:
		return false
	}
}

func isAmbiguousGatewayStatus(code int) bool {
	switch code {
	case 502, 503, 504, 520, 524:
		return true
	default:
		return false
	}
}

func isFailoverStatus(code int) bool {
	return isPreOriginStatus(code) || isAmbiguousGatewayStatus(code)
}

func classifyStatusErrCat(code int) string {
	switch code {
	case 525, 526:
		return errCatTLS
	case 504, 522, 524:
		return errCatTimeout
	default:
		return errCatNetwork
	}
}

func computeHedgeDelay(primary RouteCandidate) time.Duration {
	if raw := strings.TrimSpace(os.Getenv("DEVCTL_HEDGE_DELAY_MS")); raw != "" {
		if n, err := strconv.Atoi(raw); err == nil && n > 0 {
			return time.Duration(n) * time.Millisecond
		}
	}
	if !primary.HasEWMA || primary.EWMAMS <= 0 {
		return defaultHedgeDelay
	}
	d := time.Duration(math.Round(2.0*primary.EWMAMS)) * time.Millisecond
	if d < minHedgeDelay {
		return minHedgeDelay
	}
	if d > maxHedgeDelay {
		return maxHedgeDelay
	}
	return d
}

type attemptTrace struct {
	mu       sync.Mutex
	start    time.Time
	dialMS   int64
	reused   bool
	wroteAny atomic.Bool
}

func (t *attemptTrace) effectiveDialMS() int64 {
	t.mu.Lock()
	defer t.mu.Unlock()
	if t.reused {
		return 0
	}
	return t.dialMS
}

func attachAttemptTrace(req *http.Request) (*http.Request, *attemptTrace) {
	tr := &attemptTrace{}
	ct := &httptrace.ClientTrace{
		ConnectStart: func(_, _ string) {
			tr.mu.Lock()
			tr.start = time.Now()
			tr.mu.Unlock()
		},
		ConnectDone: func(_, _ string, err error) {
			tr.mu.Lock()
			if err == nil && !tr.start.IsZero() {
				tr.dialMS = max(int64(0), time.Since(tr.start).Milliseconds())
			}
			tr.mu.Unlock()
		},
		GotConn: func(info httptrace.GotConnInfo) {
			tr.mu.Lock()
			tr.reused = info.Reused
			tr.mu.Unlock()
		},
		WroteHeaders: func() {
			tr.wroteAny.Store(true)
		},
		WroteRequest: func(_ httptrace.WroteRequestInfo) {
			tr.wroteAny.Store(true)
		},
	}
	return req.WithContext(httptrace.WithClientTrace(req.Context(), ct)), tr
}

type attemptOutcome struct {
	idx       int
	baseURL   string
	resp      *http.Response
	dialMS    int64
	headerDur time.Duration
	wroteAny  bool
	err       error
}

func drainAndCloseBody(resp *http.Response) {
	if resp == nil || resp.Body == nil {
		return
	}
	_, _ = io.Copy(io.Discard, io.LimitReader(resp.Body, 64*1024))
	_ = resp.Body.Close()
}

func (d *poolDaemon) doSingleAttempt(ctx context.Context, r *http.Request, baseURL string, body replayBody, retries int) attemptOutcome {
	upReq, err := d.buildUpstreamRequest(ctx, r, baseURL, body, retries)
	if err != nil {
		return attemptOutcome{baseURL: baseURL, err: err}
	}
	upReq, tr := attachAttemptTrace(upReq)
	t0 := time.Now()
	resp, err := d.clientFor(baseURL).Do(upReq)
	headerDur := time.Since(t0)
	return attemptOutcome{
		baseURL:   baseURL,
		resp:      resp,
		dialMS:    tr.effectiveDialMS(),
		headerDur: headerDur,
		wroteAny:  tr.wroteAny.Load(),
		err:       err,
	}
}

func (d *poolDaemon) writeTotalOutage(w http.ResponseWriter, errCat string) {
	if errCat == "" {
		errCat = errCatNetwork
	}
	cat := sanitizeErrCat(errCat)
	n := max(1, d.router.PoolSize())
	w.Header().Set(hdrErrCat, cat)
	w.Header().Set(hdrOutagePaths, strconv.Itoa(n))
	http.Error(w, formatTotalOutageLine(n, cat), http.StatusBadGateway)
}

func (d *poolDaemon) finishUpstreamResponse(w http.ResponseWriter, r *http.Request, out attemptOutcome) {
	defer out.resp.Body.Close()
	w.Header().Set(hdrDialMS, strconv.FormatInt(out.dialMS, 10))
	if r.Method == http.MethodGet && r.URL.Path == "/v1/health" && out.resp.StatusCode == http.StatusOK {
		rawHealth, err := io.ReadAll(out.resp.Body)
		if err == nil {
			if _, updated := ingestHealthAdvertisedIngress(rawHealth); updated {
				d.refreshRouterPool()
			}
			out.resp.Body = io.NopCloser(bytes.NewReader(rawHealth))
		}
	}
	d.streamResponseBack(w, out.resp, out.baseURL)
	d.maybeScheduleUpdateCheck(r.URL.Path, out.resp.StatusCode, out.baseURL)
}

func (d *poolDaemon) forwardSideEffecting(w http.ResponseWriter, r *http.Request, cands []RouteCandidate, body replayBody) {
	lastCat := errCatNetwork
	for idx, cand := range cands {
		out := d.doSingleAttempt(r.Context(), r, cand.URL, body, idx)
		if out.err != nil {
			if errors.Is(r.Context().Err(), context.Canceled) {
				return
			}
			d.dropClient(cand.URL)
			cat := classifyFailureErr(out.err)
			if !out.wroteAny {
				d.router.RecordPreOriginFailure(cand.URL, 0)
				lastCat = cat
				continue
			}
			d.router.RecordAmbiguousFailure(cand.URL, 0)
			w.Header().Set("X-Devctl-Endpoint", cand.URL)
			w.Header().Set(hdrErrCat, cat)
			http.Error(w, out.err.Error(), http.StatusBadGateway)
			return
		}
		d.lastWireNano.Store(time.Now().UnixNano())
		code := out.resp.StatusCode
		if isPreOriginStatus(code) {
			d.router.RecordPreOriginFailure(cand.URL, code)
			lastCat = classifyStatusErrCat(code)
			drainAndCloseBody(out.resp)
			continue
		}
		if isAmbiguousGatewayStatus(code) {
			d.router.RecordAmbiguousFailure(cand.URL, code)
			d.finishUpstreamResponse(w, r, out)
			return
		}
		d.router.RecordSuccess(cand.URL, code, out.headerDur)
		d.finishUpstreamResponse(w, r, out)
		return
	}
	d.writeTotalOutage(w, lastCat)
}

func (d *poolDaemon) recordGETFailure(out attemptOutcome) string {
	if out.err != nil {
		d.dropClient(out.baseURL)
		if out.wroteAny {
			d.router.RecordAmbiguousFailure(out.baseURL, 0)
		} else {
			d.router.RecordPreOriginFailure(out.baseURL, 0)
		}
		return classifyFailureErr(out.err)
	}
	code := out.resp.StatusCode
	if isPreOriginStatus(code) {
		d.router.RecordPreOriginFailure(out.baseURL, code)
	} else {
		d.router.RecordAmbiguousFailure(out.baseURL, code)
	}
	drainAndCloseBody(out.resp)
	return classifyStatusErrCat(code)
}

func isUsableGETOutcome(out attemptOutcome) bool {
	return out.err == nil && out.resp != nil && !isFailoverStatus(out.resp.StatusCode)
}

func (d *poolDaemon) forwardSequentialGET(w http.ResponseWriter, r *http.Request, cands []RouteCandidate, startRetries int, initialCat string) {
	lastCat := initialCat
	if lastCat == "" {
		lastCat = errCatNetwork
	}
	for offset, cand := range cands {
		out := d.doSingleAttempt(r.Context(), r, cand.URL, replayBody{replayable: true}, startRetries+offset)
		if errors.Is(r.Context().Err(), context.Canceled) {
			drainAndCloseBody(out.resp)
			return
		}
		if isUsableGETOutcome(out) {
			d.lastWireNano.Store(time.Now().UnixNano())
			d.router.RecordSuccess(cand.URL, out.resp.StatusCode, out.headerDur)
			d.finishUpstreamResponse(w, r, out)
			return
		}
		lastCat = d.recordGETFailure(out)
	}
	d.writeTotalOutage(w, lastCat)
}

func (d *poolDaemon) launchGETBranch(ctx context.Context, r *http.Request, idx int, baseURL string, ch chan<- attemptOutcome) {
	go func() {
		out := d.doSingleAttempt(ctx, r, baseURL, replayBody{replayable: true}, idx)
		out.idx = idx
		ch <- out
	}()
}

func discardPendingBranch(cancel context.CancelFunc, ch <-chan attemptOutcome) {
	cancel()
	go func() {
		loser := <-ch
		drainAndCloseBody(loser.resp)
	}()
}

type hedgedGETRace struct {
	cands   []RouteCandidate
	resCh   chan attemptOutcome
	cancels [2]context.CancelFunc
}

func (d *poolDaemon) forwardHedgedGET(w http.ResponseWriter, r *http.Request, cands []RouteCandidate) {
	race := hedgedGETRace{
		cands: cands,
		resCh: make(chan attemptOutcome, 2),
	}
	ctx0, cancel0 := context.WithCancel(r.Context())
	defer cancel0()
	race.cancels[0] = cancel0
	d.launchGETBranch(ctx0, r, 0, cands[0].URL, race.resCh)

	timer := time.NewTimer(computeHedgeDelay(cands[0]))
	defer timer.Stop()

	select {
	case <-r.Context().Done():
		discardPendingBranch(cancel0, race.resCh)
		return
	case out0 := <-race.resCh:
		if isUsableGETOutcome(out0) {
			d.lastWireNano.Store(time.Now().UnixNano())
			d.router.RecordSuccess(out0.baseURL, out0.resp.StatusCode, out0.headerDur)
			d.finishUpstreamResponse(w, r, out0)
			return
		}
		lastCat := d.recordGETFailure(out0)
		d.forwardSequentialGET(w, r, cands[1:], 1, lastCat)
		return
	case <-timer.C:
	}

	ctx1, cancel1 := context.WithCancel(r.Context())
	defer cancel1()
	race.cancels[1] = cancel1
	d.launchGETBranch(ctx1, r, 1, cands[1].URL, race.resCh)
	d.settleTwoGETBranches(w, r, race)
}

func (d *poolDaemon) settleTwoGETBranches(w http.ResponseWriter, r *http.Request, race hedgedGETRace) {
	first := <-race.resCh
	otherCancel := race.cancels[1]
	if first.idx == 1 {
		otherCancel = race.cancels[0]
	}
	if errors.Is(r.Context().Err(), context.Canceled) {
		drainAndCloseBody(first.resp)
		discardPendingBranch(otherCancel, race.resCh)
		return
	}
	if isUsableGETOutcome(first) {
		discardPendingBranch(otherCancel, race.resCh)
		d.lastWireNano.Store(time.Now().UnixNano())
		d.router.RecordSuccess(first.baseURL, first.resp.StatusCode, first.headerDur)
		d.finishUpstreamResponse(w, r, first)
		return
	}
	lastCat := d.recordGETFailure(first)

	second := <-race.resCh
	if errors.Is(r.Context().Err(), context.Canceled) {
		drainAndCloseBody(second.resp)
		return
	}
	if isUsableGETOutcome(second) {
		d.lastWireNano.Store(time.Now().UnixNano())
		d.router.RecordSuccess(second.baseURL, second.resp.StatusCode, second.headerDur)
		d.finishUpstreamResponse(w, r, second)
		return
	}
	lastCat = d.recordGETFailure(second)
	d.forwardSequentialGET(w, r, race.cands[2:], 2, lastCat)
}
