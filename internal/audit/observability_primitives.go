package audit

import (
	"fmt"
	"sort"
	"strconv"
	"strings"
)

// ObservabilityReport holds E2E latency, primitive quality, and spill readback metrics.
type ObservabilityReport struct {
	E2ELatency     E2ELatencyReport     `json:"e2e_latency"`
	SpillReadback  SpillReadbackReport  `json:"spill_readback"`
	EditQuality    EditQualityReport    `json:"edit_quality"`
	ReadPagination ReadPaginationReport `json:"read_pagination"`
	RunTermination RunTerminationReport `json:"run_termination"`
}

// SpillReadbackReport tracks unique spilled run commands read back via read_file.
type SpillReadbackReport struct {
	UniqueSpilledRuns     int     `json:"unique_spilled_runs"`
	UniqueSpilledReadBack int     `json:"unique_spilled_read_back"`
	Rate                  float64 `json:"rate"`
	SpillReadbackCalls    int     `json:"spill_readback_calls"`
}

// EditQualityReport tracks edit_file match tiers and closed file_err distributions.
type EditQualityReport struct {
	N                  int            `json:"n"`
	TierCounts         map[string]int `json:"tier_counts"`
	FileErrCounts      map[string]int `json:"file_err_counts"`
	WriteFileErrCounts map[string]int `json:"write_file_err_counts,omitempty"`
}

// ReadPaginationReport tracks read_file slice pagination statistics.
type ReadPaginationReport struct {
	N              int            `json:"n"`
	SliceTruncated int            `json:"slice_truncated"`
	ContinueModes  map[string]int `json:"continue_modes"`
	TotalReadLines int            `json:"total_read_lines"`
	TotalReadBytes int64          `json:"total_read_bytes"`
}

// RunTerminationReport tracks run termination reasons and POSIX signals.
type RunTerminationReport struct {
	N           int            `json:"n"`
	TermReasons map[string]int `json:"term_reasons"`
	ExitSigs    map[string]int `json:"exit_sigs,omitempty"`
}

func populatePrimitiveObservability(rep *ObservabilityReport, events []parsedEvent) {
	rep.SpillReadback = computeSpillReadback(events)
	rep.EditQuality = computeEditQuality(events)
	rep.ReadPagination = computeReadPagination(events)
	rep.RunTermination = computeRunTermination(events)
}

func computeSpillReadback(events []parsedEvent) SpillReadbackReport {
	spilledIDs := map[string]bool{}
	readBackIDs := map[string]bool{}
	calls := 0
	for _, ev := range events {
		if (ev.Op == "run-shell" || ev.Op == "run-argv") && ev.Truncated && ev.SpillID != "" {
			spilledIDs[ev.SpillID] = true
		}
		if ev.Op == "read_file" && ev.SpillReadback {
			calls++
			if ev.SpillID != "" {
				readBackIDs[ev.SpillID] = true
			}
		}
	}
	uniqueRead := 0
	for id := range spilledIDs {
		if readBackIDs[id] {
			uniqueRead++
		}
	}
	return SpillReadbackReport{
		UniqueSpilledRuns:     len(spilledIDs),
		UniqueSpilledReadBack: uniqueRead,
		Rate:                  safeRatio(uniqueRead, len(spilledIDs)),
		SpillReadbackCalls:    calls,
	}
}

func computeEditQuality(events []parsedEvent) EditQualityReport {
	rep := EditQualityReport{
		TierCounts:    map[string]int{},
		FileErrCounts: map[string]int{},
	}
	for _, ev := range events {
		accumulateEditQuality(&rep, ev.Event)
	}
	return rep
}

func accumulateEditQuality(rep *EditQualityReport, ev Event) {
	if ev.Op == "write_file" && ev.FileErr != "" {
		if rep.WriteFileErrCounts == nil {
			rep.WriteFileErrCounts = map[string]int{}
		}
		rep.WriteFileErrCounts[ev.FileErr]++
		return
	}
	hasTier := ev.MatchTier >= 1 && ev.MatchTier <= 4
	if ev.Op != "edit_file" || (!hasTier && ev.FileErr == "") {
		return
	}
	rep.N++
	if hasTier {
		rep.TierCounts[strconv.Itoa(ev.MatchTier)]++
	}
	if ev.FileErr != "" {
		rep.FileErrCounts[ev.FileErr]++
	}
}

func computeReadPagination(events []parsedEvent) ReadPaginationReport {
	rep := ReadPaginationReport{ContinueModes: map[string]int{}}
	for _, ev := range events {
		if ev.Op != "read_file" {
			continue
		}
		if ev.ContinueMode == "" && ev.ReadLines == 0 && ev.ReadBytes == 0 && !ev.SliceTruncated {
			continue
		}
		rep.N++
		if ev.SliceTruncated {
			rep.SliceTruncated++
		}
		if ev.ContinueMode != "" {
			rep.ContinueModes[ev.ContinueMode]++
		}
		rep.TotalReadLines += ev.ReadLines
		rep.TotalReadBytes += ev.ReadBytes
	}
	return rep
}

func computeRunTermination(events []parsedEvent) RunTerminationReport {
	rep := RunTerminationReport{TermReasons: map[string]int{}}
	for _, ev := range events {
		if ev.Op != "run-shell" && ev.Op != "run-argv" {
			continue
		}
		if ev.TermReason == "" {
			continue
		}
		rep.N++
		rep.TermReasons[ev.TermReason]++
		if ev.TermReason == TermSignal && ev.ExitSig > 0 {
			if rep.ExitSigs == nil {
				rep.ExitSigs = map[string]int{}
			}
			rep.ExitSigs[strconv.Itoa(ev.ExitSig)]++
		}
	}
	return rep
}

func formatObservabilityText(obs ObservabilityReport) string {
	var b strings.Builder
	b.WriteString("[observability]\n")
	e2e := obs.E2ELatency
	if e2e.Samples == 0 {
		b.WriteString("  e2e_latency: n=0 (n/a)\n")
	} else {
		fmt.Fprintf(&b, "  e2e_latency: n=%d client_p50=%dms client_p95=%dms server_p50=%dms server_p95=%dms dial_p50=%dms dial_p95=%dms\n",
			e2e.Samples, e2e.ClientP50MS, e2e.ClientP95MS, e2e.ServerP50MS, e2e.ServerP95MS, e2e.DialP50MS, e2e.DialP95MS)
	}
	sr := obs.SpillReadback
	if sr.UniqueSpilledRuns == 0 {
		fmt.Fprintf(&b, "  spill_readback=n/a (0/0, n=0) calls=%d\n", sr.SpillReadbackCalls)
	} else {
		fmt.Fprintf(&b, "  spill_readback=%.0f%% (%d/%d, n=%d) calls=%d\n",
			sr.Rate*100, sr.UniqueSpilledReadBack, sr.UniqueSpilledRuns, sr.UniqueSpilledRuns, sr.SpillReadbackCalls)
	}
	eq := obs.EditQuality
	if eq.N == 0 {
		b.WriteString("  edit_quality=n/a (n=0)\n")
	} else {
		fmt.Fprintf(&b, "  edit_quality=t1:%d t2:%d t3:%d t4:%d file_err=%s n=%d\n",
			eq.TierCounts["1"], eq.TierCounts["2"], eq.TierCounts["3"], eq.TierCounts["4"],
			formatSortedCounts(eq.FileErrCounts), eq.N)
	}
	return b.String()
}

func formatSortedCounts(m map[string]int) string {
	if len(m) == 0 {
		return "{}"
	}
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	parts := make([]string, 0, len(keys))
	for _, k := range keys {
		parts = append(parts, fmt.Sprintf("%s:%d", k, m[k]))
	}
	return "{" + strings.Join(parts, ",") + "}"
}
