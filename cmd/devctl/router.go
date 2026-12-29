package main

import (
	"math"
	"os"
	"sort"
	"strconv"
	"sync"
	"time"
)

const (
	routeHealthy  = "healthy"
	routeDegraded = "degraded"
	routeOpen     = "open"
	routeHalfOpen = "half_open"

	ewmaAlpha              = 0.3
	defaultBreakerBase     = 15 * time.Second
	maxBreakerMultiplier   = 8 // 15s * 8 = 120s cap
	defaultHysteresisDwell = 30 * time.Second
	defaultProbeInterval   = 30 * time.Second
	hysteresisRatio        = 0.75
	hysteresisMinDeltaMS   = 50.0
)

type RouteCandidate struct {
	URL     string
	Source  string
	State   string
	HasEWMA bool
	EWMAMS  float64
}

type RouteSnapshot struct {
	URL            string `json:"url"`
	Source         string `json:"source"`
	State          string `json:"state"`
	Active         bool   `json:"active"`
	EWMAMS         int64  `json:"ewma_ms"`
	ConsecFailures int    `json:"consec_failures"`
	LastStatus     int    `json:"last_status"`
	LastProbeAgeMS int64  `json:"last_probe_age_ms"`
	CooldownRemMS  int64  `json:"cooldown_rem_ms"`
}

type RoutesResponse struct {
	Routes []RouteSnapshot `json:"routes"`
}

type routeNode struct {
	url            string
	source         string
	order          int
	state          string
	hasEWMA        bool
	ewmaMS         float64
	consecFailures int
	openCycles     int
	openUntil      time.Time
	lastStatus     int
	lastProbeAt    time.Time
	halfOpenDue    bool
}

type RouteScorer struct {
	mu            sync.Mutex
	now           func() time.Time
	order         []string
	nodes         map[string]*routeNode
	activeURL     string
	lastSwitchAt  time.Time
	baseCooldown  time.Duration
	dwellWindow   time.Duration
	probeInterval time.Duration
}

func envDurationMS(key string, fallback time.Duration) time.Duration {
	if raw := os.Getenv(key); raw != "" {
		if n, err := strconv.Atoi(raw); err == nil && n > 0 {
			return time.Duration(n) * time.Millisecond
		}
	}
	return fallback
}

func newRouteScorer(entries []IngressEntry, clock func() time.Time) *RouteScorer {
	if clock == nil {
		clock = time.Now
	}
	rs := &RouteScorer{
		now:           clock,
		nodes:         make(map[string]*routeNode, len(entries)),
		baseCooldown:  envDurationMS("DEVCTL_BREAKER_BASE_MS", defaultBreakerBase),
		dwellWindow:   envDurationMS("DEVCTL_DWELL_MS", defaultHysteresisDwell),
		probeInterval: envDurationMS("DEVCTL_PROBE_INTERVAL_MS", defaultProbeInterval),
	}
	rs.applyEntriesLocked(entries)
	return rs
}

func (r *RouteScorer) UpdatePool(entries []IngressEntry) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.applyEntriesLocked(entries)
}

func (r *RouteScorer) PoolSize() int {
	r.mu.Lock()
	defer r.mu.Unlock()
	return len(r.order)
}

func (r *RouteScorer) applyEntriesLocked(entries []IngressEntry) {
	now := r.now()
	nextNodes := make(map[string]*routeNode, len(entries))
	nextOrder := make([]string, 0, len(entries))
	for idx, e := range entries {
		if e.URL == "" || nextNodes[e.URL] != nil {
			continue
		}
		node := r.nodes[e.URL]
		if node == nil {
			node = &routeNode{url: e.URL, state: routeHealthy}
		}
		node.source = e.Source
		node.order = idx
		nextNodes[e.URL] = node
		nextOrder = append(nextOrder, e.URL)
	}
	r.nodes = nextNodes
	r.order = nextOrder
	if r.activeURL == "" || r.nodes[r.activeURL] == nil {
		if len(r.order) > 0 {
			r.activeURL = r.order[0]
			r.lastSwitchAt = now
		} else {
			r.activeURL = ""
		}
	}
	r.refreshActiveLocked(now)
}

func (r *RouteScorer) advanceCooldownsLocked(now time.Time) {
	for _, u := range r.order {
		n := r.nodes[u]
		if n.state == routeOpen && !now.Before(n.openUntil) {
			n.state = routeHalfOpen
			n.halfOpenDue = true
		}
	}
}

func (r *RouteScorer) backoffForCycle(cycle int) time.Duration {
	mult := 1
	for i := 1; i < cycle && mult < maxBreakerMultiplier; i++ {
		mult *= 2
	}
	if mult > maxBreakerMultiplier {
		mult = maxBreakerMultiplier
	}
	return time.Duration(mult) * r.baseCooldown
}

func compareHealthyNodes(a, b *routeNode) bool {
	if a.hasEWMA != b.hasEWMA {
		return a.hasEWMA
	}
	if a.hasEWMA && math.Abs(a.ewmaMS-b.ewmaMS) > 1e-6 {
		return a.ewmaMS < b.ewmaMS
	}
	return a.order < b.order
}

func (r *RouteScorer) bestHealthyLocked() *routeNode {
	var best *routeNode
	for _, u := range r.order {
		n := r.nodes[u]
		if n.state != routeHealthy {
			continue
		}
		if best == nil || compareHealthyNodes(n, best) {
			best = n
		}
	}
	return best
}

func (r *RouteScorer) fallbackActiveLocked() string {
	for _, st := range []string{routeHalfOpen, routeDegraded} {
		for _, u := range r.order {
			if r.nodes[u].state == st {
				return u
			}
		}
	}
	var earliest *routeNode
	for _, u := range r.order {
		n := r.nodes[u]
		if earliest == nil || n.openUntil.Before(earliest.openUntil) {
			earliest = n
		}
	}
	if earliest != nil {
		return earliest.url
	}
	return ""
}

func challengerBeatsActive(challenger, active *routeNode) bool {
	if challenger == nil || active == nil || challenger.url == active.url {
		return false
	}
	if !challenger.hasEWMA || !active.hasEWMA {
		return false
	}
	if challenger.ewmaMS > hysteresisRatio*active.ewmaMS {
		return false
	}
	return (active.ewmaMS - challenger.ewmaMS) >= hysteresisMinDeltaMS
}

func (r *RouteScorer) refreshActiveLocked(now time.Time) {
	r.advanceCooldownsLocked(now)
	if len(r.order) == 0 {
		r.activeURL = ""
		return
	}
	cur := r.nodes[r.activeURL]
	bestHealthy := r.bestHealthyLocked()
	if cur == nil || cur.state != routeHealthy {
		next := ""
		if bestHealthy != nil {
			next = bestHealthy.url
		} else {
			next = r.fallbackActiveLocked()
		}
		if next != "" && next != r.activeURL {
			r.activeURL = next
			r.lastSwitchAt = now
		}
		return
	}
	if now.Sub(r.lastSwitchAt) >= r.dwellWindow && challengerBeatsActive(bestHealthy, cur) {
		r.activeURL = bestHealthy.url
		r.lastSwitchAt = now
	}
}

func toCandidate(n *routeNode) RouteCandidate {
	return RouteCandidate{
		URL:     n.url,
		Source:  n.source,
		State:   n.state,
		HasEWMA: n.hasEWMA,
		EWMAMS:  n.ewmaMS,
	}
}

func statePriority(st string) int {
	switch st {
	case routeHealthy:
		return 0
	case routeHalfOpen:
		return 1
	case routeDegraded:
		return 2
	default:
		return 3
	}
}

func (r *RouteScorer) RankCandidates() []RouteCandidate {
	r.mu.Lock()
	defer r.mu.Unlock()
	now := r.now()
	r.refreshActiveLocked(now)

	nonOpen := make([]*routeNode, 0, len(r.order))
	openNodes := make([]*routeNode, 0, len(r.order))
	for _, u := range r.order {
		n := r.nodes[u]
		if n.state == routeOpen {
			openNodes = append(openNodes, n)
		} else {
			nonOpen = append(nonOpen, n)
		}
	}
	if len(nonOpen) > 0 {
		activeURL := r.activeURL
		sort.SliceStable(nonOpen, func(i, j int) bool {
			a, b := nonOpen[i], nonOpen[j]
			if (a.url == activeURL) != (b.url == activeURL) {
				return a.url == activeURL
			}
			pa, pb := statePriority(a.state), statePriority(b.state)
			if pa != pb {
				return pa < pb
			}
			return compareHealthyNodes(a, b)
		})
		out := make([]RouteCandidate, len(nonOpen))
		for i, n := range nonOpen {
			out[i] = toCandidate(n)
		}
		return out
	}
	sort.SliceStable(openNodes, func(i, j int) bool {
		if !openNodes[i].openUntil.Equal(openNodes[j].openUntil) {
			return openNodes[i].openUntil.Before(openNodes[j].openUntil)
		}
		return openNodes[i].order < openNodes[j].order
	})
	out := make([]RouteCandidate, len(openNodes))
	for i, n := range openNodes {
		out[i] = toCandidate(n)
	}
	return out
}

func (r *RouteScorer) recordSuccessLocked(url string, status int, headerDur time.Duration, isProbe bool) {
	now := r.now()
	n := r.nodes[url]
	if n == nil {
		return
	}
	if isProbe {
		n.lastProbeAt = now
		n.halfOpenDue = false
	}
	if status > 0 {
		n.lastStatus = status
	}
	if status >= 200 && status < 300 {
		sampleMS := max(0.01, float64(headerDur.Microseconds())/1000.0)
		if !n.hasEWMA {
			n.ewmaMS = sampleMS
			n.hasEWMA = true
		} else {
			n.ewmaMS = ewmaAlpha*sampleMS + (1.0-ewmaAlpha)*n.ewmaMS
		}
		n.state = routeHealthy
		n.consecFailures = 0
		n.openCycles = 0
		n.openUntil = time.Time{}
		n.halfOpenDue = false
	}
	r.refreshActiveLocked(now)
}

func (r *RouteScorer) RecordSuccess(url string, status int, headerDur time.Duration) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.recordSuccessLocked(url, status, headerDur, false)
}

func (r *RouteScorer) RecordProbeSuccess(url string, status int, headerDur time.Duration) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.recordSuccessLocked(url, status, headerDur, true)
}

func (r *RouteScorer) tripOpenLocked(n *routeNode, now time.Time) {
	n.state = routeOpen
	n.openCycles++
	n.openUntil = now.Add(r.backoffForCycle(n.openCycles))
	n.halfOpenDue = false
}

func (r *RouteScorer) recordFailureLocked(url string, status int, immediateOpen, isProbe bool) {
	now := r.now()
	r.advanceCooldownsLocked(now)
	n := r.nodes[url]
	if n == nil {
		return
	}
	if isProbe {
		n.lastProbeAt = now
		n.halfOpenDue = false
	}
	if status > 0 {
		n.lastStatus = status
	}
	n.consecFailures++
	if immediateOpen || n.state == routeHalfOpen || n.consecFailures >= 2 {
		r.tripOpenLocked(n, now)
	} else if n.state == routeHealthy {
		n.state = routeDegraded
	}
	r.refreshActiveLocked(now)
}

func (r *RouteScorer) RecordPreOriginFailure(url string, status int) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.recordFailureLocked(url, status, false, false)
}

func (r *RouteScorer) RecordProbeFailure(url string, status int) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.recordFailureLocked(url, status, false, true)
}

func (r *RouteScorer) RecordAmbiguousFailure(url string, status int) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.recordFailureLocked(url, status, true, false)
}

func (r *RouteScorer) DueProbes(activeWireIdle bool) []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	now := r.now()
	r.refreshActiveLocked(now)
	var due []string
	for _, u := range r.order {
		n := r.nodes[u]
		if u == r.activeURL && n.state == routeHealthy {
			if activeWireIdle {
				due = append(due, u)
			}
			continue
		}
		if n.halfOpenDue || n.lastProbeAt.IsZero() || now.Sub(n.lastProbeAt) >= r.probeInterval {
			due = append(due, u)
		}
	}
	return due
}

func (r *RouteScorer) Snapshot() RoutesResponse {
	r.mu.Lock()
	defer r.mu.Unlock()
	now := r.now()
	r.refreshActiveLocked(now)
	out := make([]RouteSnapshot, 0, len(r.order))
	for _, u := range r.order {
		n := r.nodes[u]
		ewma := int64(0)
		if n.hasEWMA {
			ewma = int64(math.Round(n.ewmaMS))
		}
		probeAge := int64(-1)
		if !n.lastProbeAt.IsZero() {
			probeAge = max(int64(0), now.Sub(n.lastProbeAt).Milliseconds())
		}
		cooldownRem := int64(0)
		if n.state == routeOpen && n.openUntil.After(now) {
			cooldownRem = n.openUntil.Sub(now).Milliseconds()
		}
		out = append(out, RouteSnapshot{
			URL:            n.url,
			Source:         n.source,
			State:          n.state,
			Active:         n.url == r.activeURL,
			EWMAMS:         ewma,
			ConsecFailures: n.consecFailures,
			LastStatus:     n.lastStatus,
			LastProbeAgeMS: probeAge,
			CooldownRemMS:  cooldownRem,
		})
	}
	return RoutesResponse{Routes: out}
}
