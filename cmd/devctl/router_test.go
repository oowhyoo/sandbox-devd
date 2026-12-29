package main

import (
	"encoding/json"
	"math"
	"testing"
	"time"
)

func TestRouteScorerEWMAHysteresisAndNoBlindSnapBack(t *testing.T) {
	now := time.Unix(1798500000, 0)
	clock := func() time.Time { return now }

	entries := []IngressEntry{
		{URL: "https://a.example.com", Source: ingressSourceSeed},
		{URL: "https://b.example.com", Source: ingressSourceSeed},
	}
	rs := newRouteScorer(entries, clock)

	// Initial active path is first seed entry.
	cands := rs.RankCandidates()
	if len(cands) != 2 || cands[0].URL != "https://a.example.com" {
		t.Fatalf("initial candidates = %+v", cands)
	}

	// Seed EWMA on A: 200ms, then 100ms -> 0.3*100 + 0.7*200 = 170ms.
	rs.RecordSuccess("https://a.example.com", 200, 200*time.Millisecond)
	rs.RecordSuccess("https://a.example.com", 200, 100*time.Millisecond)
	snap := rs.Snapshot()
	if snap.Routes[0].EWMAMS != 170 {
		t.Fatalf("EWMA after 200ms,100ms = %d, want 170", snap.Routes[0].EWMAMS)
	}

	// B is much faster (80ms: 80 <= 0.75*170=127.5 and 170-80=90 >= 50),
	// but dwell window (30s) has NOT elapsed yet -> A stays sticky.
	rs.RecordProbeSuccess("https://b.example.com", 200, 80*time.Millisecond)
	now = now.Add(10 * time.Second)
	if got := rs.RankCandidates()[0].URL; got != "https://a.example.com" {
		t.Fatalf("expected A sticky inside 30s dwell window, got %s", got)
	}

	// After 31s dwell, challenger B beats A by >=25% and >=50ms -> switches to B.
	now = now.Add(21 * time.Second)
	if got := rs.RankCandidates()[0].URL; got != "https://b.example.com" {
		t.Fatalf("expected switch to faster B after dwell window, got %s", got)
	}

	// Advance 10 minutes (> old 180s cooldown) while A improves slightly to 65ms:
	// 80 - 65 = 15ms (< 50ms delta) -> MUST NOT snap back to base_url A!
	rs.RecordProbeSuccess("https://a.example.com", 200, 65*time.Millisecond)
	rs.RecordProbeSuccess("https://a.example.com", 200, 65*time.Millisecond)
	rs.RecordProbeSuccess("https://a.example.com", 200, 65*time.Millisecond)
	rs.RecordProbeSuccess("https://a.example.com", 200, 65*time.Millisecond)
	now = now.Add(10 * time.Minute)
	if got := rs.RankCandidates()[0].URL; got != "https://b.example.com" {
		t.Fatalf("expected zero blind snap-back to base_url A when hysteresis threshold unmet, got %s", got)
	}
}

func TestRouteScorerCircuitBreakerBackoffAndRecovery(t *testing.T) {
	now := time.Unix(1798500000, 0)
	clock := func() time.Time { return now }

	entries := []IngressEntry{
		{URL: "https://a.example.com", Source: ingressSourceSeed},
		{URL: "https://b.example.com", Source: ingressSourceAdvertised},
	}
	rs := newRouteScorer(entries, clock)

	// 1st pre-origin failure marks A degraded and promotes healthy B immediately.
	rs.RecordPreOriginFailure("https://a.example.com", 530)
	cands := rs.RankCandidates()
	if cands[0].URL != "https://b.example.com" || cands[1].State != routeDegraded {
		t.Fatalf("after 1st pre-origin failure, cands = %+v", cands)
	}

	// 2nd consecutive pre-origin/probe failure opens circuit on A with 15s cooldown.
	rs.RecordProbeFailure("https://a.example.com", 530)
	snap1 := rs.Snapshot()
	if snap1.Routes[0].State != routeOpen || math.Abs(float64(snap1.Routes[0].CooldownRemMS-15000)) > 5 {
		t.Fatalf("expected A open with 15000ms cooldown, got %+v", snap1.Routes[0])
	}
	// While open and B is healthy, RankCandidates omits open A.
	if got := rs.RankCandidates(); len(got) != 1 || got[0].URL != "https://b.example.com" {
		t.Fatalf("expected only healthy B while A is open, got %+v", got)
	}

	// Cooldown elapses -> half_open; failed probe re-opens at 30s -> 60s -> 120s cap.
	wantCooldowns := []int64{30000, 60000, 120000, 120000}
	prevWait := 15 * time.Second
	for _, wantMS := range wantCooldowns {
		now = now.Add(prevWait)
		if st := rs.Snapshot().Routes[0].State; st != routeHalfOpen {
			t.Fatalf("expected half_open after %v, got %s", prevWait, st)
		}
		rs.RecordProbeFailure("https://a.example.com", 522)
		s := rs.Snapshot().Routes[0]
		if s.State != routeOpen || s.CooldownRemMS != wantMS {
			t.Fatalf("expected open cooldown %dms, got state=%s rem=%d", wantMS, s.State, s.CooldownRemMS)
		}
		prevWait = time.Duration(wantMS) * time.Millisecond
	}

	// Cooldown elapses -> half_open; single 200 probe restores healthy and resets backoff to 15s.
	now = now.Add(120 * time.Second)
	rs.RecordProbeSuccess("https://a.example.com", 200, 40*time.Millisecond)
	sHealthy := rs.Snapshot().Routes[0]
	if sHealthy.State != routeHealthy || sHealthy.ConsecFailures != 0 || sHealthy.CooldownRemMS != 0 {
		t.Fatalf("expected A restored healthy, got %+v", sHealthy)
	}

	// Ambiguous post-send failure on B trips immediately to open on 1st failure (15s).
	rs.RecordAmbiguousFailure("https://b.example.com", 504)
	sB := rs.Snapshot().Routes[1]
	if sB.State != routeOpen || sB.CooldownRemMS != 15000 {
		t.Fatalf("expected B immediately open (15s) on ambiguous 504, got %+v", sB)
	}
	if active := rs.RankCandidates()[0].URL; active != "https://a.example.com" {
		t.Fatalf("expected active promoted back to healthy A, got %s", active)
	}
}

func TestRouteScorerSinglePathNeverLockedOutAndSnapshotJSON(t *testing.T) {
	now := time.Unix(1798500000, 0)
	rs := newRouteScorer([]IngressEntry{{URL: "https://sole.example.com", Source: ingressSourceSeed}}, func() time.Time { return now })

	rs.RecordAmbiguousFailure("https://sole.example.com", 502)
	rs.RecordPreOriginFailure("https://sole.example.com", 530)

	cands := rs.RankCandidates()
	if len(cands) != 1 || cands[0].URL != "https://sole.example.com" {
		t.Fatalf("single-path pool must always permit attempts, got %+v", cands)
	}

	// UpdatePool preserves existing state and appends newly advertised entries.
	rs.UpdatePool([]IngressEntry{
		{URL: "https://sole.example.com", Source: ingressSourceSeed},
		{URL: "https://adv.example.com", Source: ingressSourceAdvertised},
	})
	raw, err := json.Marshal(rs.Snapshot())
	if err != nil {
		t.Fatalf("marshal snapshot: %v", err)
	}
	var decoded map[string][]map[string]any
	if err := json.Unmarshal(raw, &decoded); err != nil {
		t.Fatalf("unmarshal snapshot: %v", err)
	}
	if len(decoded["routes"]) != 2 {
		t.Fatalf("expected 2 routes in snapshot, got %v", decoded)
	}
	for _, key := range []string{"url", "source", "state", "active", "ewma_ms", "consec_failures", "last_status", "last_probe_age_ms", "cooldown_rem_ms"} {
		if _, ok := decoded["routes"][0][key]; !ok {
			t.Errorf("missing required snapshot field %q in %v", key, decoded["routes"][0])
		}
	}
}
