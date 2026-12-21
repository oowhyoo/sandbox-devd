package audit

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"regexp"
	"sort"
	"strings"
	"time"
)

type AnalyzeOptions struct {
	LogPath, GautoPath, ShimsDir string
	Since                        time.Duration
	Now                          time.Time
}

type Report struct {
	TotalEvents           int                  `json:"total_events"`
	SkippedLines          int                  `json:"skipped_lines"`
	Versions              []VersionMetrics     `json:"versions"`
	FrictionRetries       RetryReport          `json:"friction_retries"`
	FrictionFragmentation FragmentationReport  `json:"friction_fragmentation"`
	AntiPatterns          []AntiPatternSummary `json:"anti_patterns"`
	ProgressiveCompliance ProgressiveReport    `json:"progressive_compliance"`
	Redundancy            RedundancyReport     `json:"redundancy"`
	OutputCap             OutputCapReport      `json:"output_cap"`
	Observability         ObservabilityReport  `json:"observability"`
}

type ObservabilityReport struct {
	E2ELatency E2ELatencyReport `json:"e2e_latency"`
}

type E2ELatencyReport struct {
	Samples       int   `json:"samples"`
	ClientP50MS   int64 `json:"client_p50_ms"`
	ClientP95MS   int64 `json:"client_p95_ms"`
	ServerP50MS   int64 `json:"server_p50_ms"`
	ServerP95MS   int64 `json:"server_p95_ms"`
	DialP50MS     int64 `json:"dial_p50_ms"`
	DialP95MS     int64 `json:"dial_p95_ms"`
	ServerSamples int   `json:"server_samples"`
}

type OutputCapReport struct {
	TruncatedCalls  int   `json:"truncated_calls"`
	TotalSpillBytes int64 `json:"total_spill_bytes"`
}

type VersionMetrics struct {
	CVer                 string  `json:"cver"`
	SVer                 string  `json:"sver"`
	Tag                  string  `json:"tag,omitempty"`
	Calls                int     `json:"calls"`
	Sessions             int     `json:"sessions"`
	Errors               int     `json:"errors"`
	ErrorRate            float64 `json:"error_rate"`
	P50MS                int64   `json:"p50_ms"`
	P95MS                int64   `json:"p95_ms"`
	Failovers            int     `json:"failovers"`
	FailoverRate         float64 `json:"failover_rate"`
	AutoApproved         int     `json:"auto_approved"`
	PopupsPerSession     float64 `json:"popups_per_session"`
	RemoteStallRefreshed int     `json:"remote_stall_refreshed"`
}

type RetryCluster struct {
	SID      string  `json:"sid"`
	CWD      string  `json:"cwd,omitempty"`
	GapSec   float64 `json:"gap_sec"`
	FirstCmd string  `json:"first_cmd,omitempty"`
	RetryCmd string  `json:"retry_cmd,omitempty"`
}

type RetryReport struct {
	Count    int            `json:"count"`
	Clusters []RetryCluster `json:"clusters,omitempty"`
}

type BurstItem struct {
	SID   string `json:"sid"`
	Count int    `json:"count"`
	Kind  string `json:"kind"`
}

type FragmentationReport struct {
	ProbeBursts  []BurstItem `json:"probe_bursts,omitempty"`
	JobPollLoops []BurstItem `json:"job_poll_loops,omitempty"`
}

type AntiPatternSummary struct {
	Name     string   `json:"name"`
	Count    int      `json:"count"`
	Sessions []string `json:"sessions,omitempty"`
}

type ProgressiveReport struct {
	CrossNodeSessions  int     `json:"cross_node_sessions"`
	CompliantSessions  int     `json:"compliant_sessions"`
	SkippedSessions    int     `json:"skipped_sessions"`
	ComplianceRate     float64 `json:"compliance_rate"`
	CompliantErrorRate float64 `json:"compliant_error_rate"`
	SkippedErrorRate   float64 `json:"skipped_error_rate"`
}

type RedundancyReport struct {
	OpCounts     map[string]int `json:"op_counts"`
	ZeroHitOps   []string       `json:"zero_hit_ops,omitempty"`
	ShimCounts   map[string]int `json:"shim_counts,omitempty"`
	ZeroHitShims []string       `json:"zero_hit_shims,omitempty"`
}

type parsedEvent struct {
	Event
	at time.Time
}

type gautoStats struct{ autoApproved, stallRefresh int }

var reHexSID = regexp.MustCompile(`(?:/app/|c_)([0-9a-f]{8,32})`)

func Analyze(opts AnalyzeOptions) (Report, error) {
	now := opts.Now
	if now.IsZero() {
		now = time.Now().UTC()
	}
	var cutoff time.Time
	if opts.Since > 0 {
		cutoff = now.Add(-opts.Since)
	}
	events, skipped, err := loadAuditEvents(opts.LogPath, cutoff)
	if err != nil {
		return Report{}, err
	}
	serverEvents := filterServerEvents(events)
	gautoBySID, gSkipped := loadGautoEvents(opts.GautoPath, cutoff)
	bySID := groupBySID(serverEvents)
	return Report{
		TotalEvents:           len(serverEvents),
		SkippedLines:          skipped + gSkipped,
		Versions:              computeVersions(serverEvents, gautoBySID),
		FrictionRetries:       computeRetries(bySID),
		FrictionFragmentation: computeFragmentation(bySID),
		AntiPatterns:          computeAntiPatterns(serverEvents),
		ProgressiveCompliance: computeProgressive(bySID),
		Redundancy:            computeRedundancy(serverEvents, opts.ShimsDir),
		OutputCap:             computeOutputCap(serverEvents),
		Observability:         computeObservability(events, serverEvents),
	}, nil
}

func filterServerEvents(events []parsedEvent) []parsedEvent {
	out := make([]parsedEvent, 0, len(events))
	for _, ev := range events {
		if ev.RecordKind == "" {
			out = append(out, ev)
		}
	}
	return out
}

func loadAuditEvents(path string, cutoff time.Time) ([]parsedEvent, int, error) {
	if _, err := os.Stat(path); err != nil {
		return nil, 0, err
	}
	var out []parsedEvent
	skipped := 0
	for _, p := range auditLogPaths(path) {
		n, err := appendAuditFile(p, cutoff, &out)
		skipped += n
		if err != nil {
			return nil, skipped, err
		}
	}
	return out, skipped, nil
}

func auditLogPaths(path string) []string {
	var paths []string
	for i := maxBackups; i >= 1; i-- {
		rot := fmt.Sprintf("%s.%d", path, i)
		if _, err := os.Stat(rot); err == nil {
			paths = append(paths, rot)
		}
	}
	return append(paths, path)
}

func appendAuditFile(path string, cutoff time.Time, out *[]parsedEvent) (int, error) {
	f, err := os.Open(path)
	if err != nil {
		return 0, err
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	skipped := 0
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" {
			continue
		}
		var ev Event
		if json.Unmarshal([]byte(line), &ev) != nil || ev.TS == "" {
			skipped++
			continue
		}
		ts, err := time.Parse(time.RFC3339Nano, ev.TS)
		if err != nil {
			skipped++
			continue
		}
		if cutoff.IsZero() || !ts.Before(cutoff) {
			*out = append(*out, parsedEvent{Event: ev, at: ts})
		}
	}
	return skipped, sc.Err()
}

func loadGautoEvents(path string, cutoff time.Time) (map[string]gautoStats, int) {
	res := map[string]gautoStats{}
	f, err := os.Open(strings.TrimSpace(path))
	if err != nil {
		return res, 0
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 0, 64*1024), 2*1024*1024)
	skipped := 0
	for sc.Scan() {
		if line := strings.TrimSpace(sc.Text()); line != "" && !consumeGautoLine(line, cutoff, res) {
			skipped++
		}
	}
	return res, skipped
}

func consumeGautoLine(line string, cutoff time.Time, dst map[string]gautoStats) bool {
	var raw struct {
		TS        string  `json:"ts"`
		Epoch     float64 `json:"epoch"`
		Event     string  `json:"event"`
		Type      string  `json:"type"`
		Kind      string  `json:"kind"`
		SID       string  `json:"sid"`
		SessionID string  `json:"session_id"`
		URL       string  `json:"url"`
		TabURL    string  `json:"tab_url"`
	}
	if json.Unmarshal([]byte(line), &raw) != nil {
		return false
	}
	if !cutoff.IsZero() {
		if ts, ok := parseGautoTime(raw.TS, raw.Epoch); ok && ts.Before(cutoff) {
			return true
		}
	}
	sid := extractGautoSID(raw.SID, raw.SessionID, raw.URL, raw.TabURL)
	if sid == "" {
		return true
	}
	kind := firstNonEmpty(raw.Event, raw.Type, raw.Kind)
	st := dst[sid]
	if kind == "auto_approved" {
		st.autoApproved++
	} else if kind == "remote_stall_refreshed" {
		st.stallRefresh++
	}
	dst[sid] = st
	return true
}

func parseGautoTime(tsStr string, epoch float64) (time.Time, bool) {
	if epoch > 0 {
		sec := int64(epoch)
		nsec := int64((epoch - float64(sec)) * 1e9)
		return time.Unix(sec, nsec).UTC(), true
	}
	tsStr = strings.TrimSpace(tsStr)
	if tsStr == "" {
		return time.Time{}, false
	}
	for _, layout := range []string{time.RFC3339Nano, "2006-01-02T15:04:05.999999999-0700"} {
		if ts, err := time.Parse(layout, tsStr); err == nil {
			return ts.UTC(), true
		}
	}
	return time.Time{}, false
}

func firstNonEmpty(vals ...string) string {
	for _, v := range vals {
		if v != "" {
			return v
		}
	}
	return ""
}

func extractGautoSID(vals ...string) string {
	for _, v := range vals {
		v = strings.TrimSpace(v)
		if m := reHexSID.FindStringSubmatch(v); len(m) == 2 {
			return m[1]
		}
		if v != "" && !strings.Contains(v, "/") && len(v) >= 8 {
			return v
		}
	}
	return ""
}

func groupBySID(events []parsedEvent) map[string][]parsedEvent {
	m := map[string][]parsedEvent{}
	for _, ev := range events {
		m[ev.SID] = append(m[ev.SID], ev)
	}
	for sid := range m {
		sort.SliceStable(m[sid], func(i, j int) bool { return m[sid][i].at.Before(m[sid][j].at) })
	}
	return m
}

func FormatReportText(r Report) string {
	var b strings.Builder
	fmt.Fprintf(&b, "events=%d skipped_lines=%d\n[versions]\n", r.TotalEvents, r.SkippedLines)
	for _, v := range r.Versions {
		fmt.Fprintf(&b, "  cver=%s sver=%s tag=%s calls=%d sessions=%d err=%.2f p50=%dms p95=%dms failovers=%d popups/sess=%.2f stalls=%d\n",
			v.CVer, v.SVer, v.Tag, v.Calls, v.Sessions, v.ErrorRate, v.P50MS, v.P95MS, v.Failovers, v.PopupsPerSession, v.RemoteStallRefreshed)
	}
	fmt.Fprintf(&b, "[friction_retries] count=%d\n", r.FrictionRetries.Count)
	fmt.Fprintf(&b, "[friction_fragmentation] probe_bursts=%d job_poll_loops=%d\n",
		len(r.FrictionFragmentation.ProbeBursts), len(r.FrictionFragmentation.JobPollLoops))
	fmt.Fprintf(&b, "[anti_patterns] types=%d\n", len(r.AntiPatterns))
	fmt.Fprintf(&b, "[progressive_compliance] cross_node=%d compliant=%d rate=%.2f comp_err=%.2f skip_err=%.2f\n",
		r.ProgressiveCompliance.CrossNodeSessions, r.ProgressiveCompliance.CompliantSessions,
		r.ProgressiveCompliance.ComplianceRate, r.ProgressiveCompliance.CompliantErrorRate, r.ProgressiveCompliance.SkippedErrorRate)
	fmt.Fprintf(&b, "[redundancy] zero_hit_ops=%v zero_hit_shims=%v\n", r.Redundancy.ZeroHitOps, r.Redundancy.ZeroHitShims)
	fmt.Fprintf(&b, "[output_cap] truncated=%d spill_bytes=%d\n", r.OutputCap.TruncatedCalls, r.OutputCap.TotalSpillBytes)
	e2e := r.Observability.E2ELatency
	if e2e.Samples == 0 {
		fmt.Fprintf(&b, "[observability]\n  e2e_latency: n=0 (n/a)\n")
	} else {
		fmt.Fprintf(&b, "[observability]\n  e2e_latency: n=%d client_p50=%dms client_p95=%dms server_p50=%dms server_p95=%dms dial_p50=%dms dial_p95=%dms\n",
			e2e.Samples, e2e.ClientP50MS, e2e.ClientP95MS, e2e.ServerP50MS, e2e.ServerP95MS, e2e.DialP50MS, e2e.DialP95MS)
	}
	return b.String()
}
