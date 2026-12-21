package audit

import (
	"os"
	"sort"
	"strings"
	"time"
)

var (
	knownOps = []string{
		"run-shell", "run-argv", "status", "push", "pull",
		"read_file", "write_file", "edit_file",
		"job-start", "job-list", "job-logs", "job-wait", "job-cancel",
	}
	crossNodeTools = map[string]bool{
		"ssh": true, "scp": true, "win-ps": true, "win-browser": true,
		"owrt-apply": true, "adb": true, "fastboot": true,
	}
	readOnlyProbeHeads = map[string]bool{
		"cat": true, "ls": true, "rg": true, "grep": true,
		"head": true, "tail": true, "curl": true, "find": true, "stat": true,
	}
)

func computeVersions(events []parsedEvent, gauto map[string]gautoStats) []VersionMetrics {
	type vKey struct{ cver, sver, tag string }
	type vAcc struct {
		calls, errs, failovers int
		durs                   []int64
		sids                   map[string]bool
	}
	acc := map[vKey]*vAcc{}
	for _, ev := range events {
		if ev.RecordKind != "" {
			continue
		}
		k := vKey{ev.CVer, ev.SVer, ev.Tag}
		a := acc[k]
		if a == nil {
			a = &vAcc{sids: map[string]bool{}}
			acc[k] = a
		}
		a.calls++
		a.sids[ev.SID] = true
		a.durs = append(a.durs, ev.DurMS)
		if ev.ExitCode != 0 || ev.HTTPStatus >= 400 {
			a.errs++
		}
		if ev.Retries > 0 {
			a.failovers++
		}
	}
	var out []VersionMetrics
	for k, a := range acc {
		autoApp, stalls := sumGautoForSIDs(a.sids, gauto)
		out = append(out, VersionMetrics{
			CVer: k.cver, SVer: k.sver, Tag: k.tag,
			Calls: a.calls, Sessions: len(a.sids), Errors: a.errs,
			ErrorRate: safeRatio(a.errs, a.calls), P50MS: percentileInt64(a.durs, 50), P95MS: percentileInt64(a.durs, 95),
			Failovers: a.failovers, FailoverRate: safeRatio(a.failovers, a.calls),
			AutoApproved: autoApp, PopupsPerSession: safeRatio(autoApp, len(a.sids)), RemoteStallRefreshed: stalls,
		})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].CVer+out[i].SVer+out[i].Tag < out[j].CVer+out[j].SVer+out[j].Tag })
	return out
}

func sumGautoForSIDs(sids map[string]bool, gauto map[string]gautoStats) (int, int) {
	autoApp, stalls := 0, 0
	for sid := range sids {
		st := gauto[sid]
		autoApp += st.autoApproved
		stalls += st.stallRefresh
	}
	return autoApp, stalls
}

func percentileInt64(vals []int64, pct int) int64 {
	if len(vals) == 0 {
		return 0
	}
	cp := append([]int64(nil), vals...)
	sort.Slice(cp, func(i, j int) bool { return cp[i] < cp[j] })
	idx := max(1, min(len(cp), (len(cp)*pct+99)/100))
	return cp[idx-1]
}

func safeRatio(num, den int) float64 {
	if den <= 0 {
		return 0
	}
	return float64(num) / float64(den)
}

func computeRetries(bySID map[string][]parsedEvent) RetryReport {
	var clusters []RetryCluster
	for sid, evs := range bySID {
		for i := 1; i < len(evs); i++ {
			prev, cur := evs[i-1], evs[i]
			if prev.ExitCode == 0 && prev.HTTPStatus < 400 {
				continue
			}
			if gap, ok := frictionRetryGap(prev, cur); ok {
				clusters = append(clusters, RetryCluster{
					SID: sid, CWD: cur.CWD, GapSec: gap, FirstCmd: prev.CmdHead, RetryCmd: cur.CmdHead,
				})
			}
		}
	}
	return RetryReport{Count: len(clusters), Clusters: clusters}
}

func frictionRetryGap(prev, cur parsedEvent) (float64, bool) {
	gap := cur.at.Sub(prev.at).Seconds()
	if gap < 0 || gap > 45 {
		return 0, false
	}
	if isConcurrentCall(prev, cur) {
		return 0, false
	}
	if isDistinctReadOnlyProbe(prev, cur, gap) {
		return 0, false
	}
	if prev.HTTPStatus >= 400 && (prev.CWD == cur.CWD || prev.Op == cur.Op) {
		return gap, true
	}
	if prev.CWD == cur.CWD && prev.Op == cur.Op && sameRetryHead(prev.CmdHead, cur.CmdHead) {
		return gap, true
	}
	return 0, false
}

func isConcurrentCall(prev, cur parsedEvent) bool {
	if prev.BatchID != "" && cur.BatchID != "" && prev.BatchID == cur.BatchID {
		return true
	}
	prevDone := prev.at.Add(time.Duration(max(0, prev.DurMS)) * time.Millisecond)
	if prev.ClientSentMS > 0 && cur.ClientSentMS > 0 {
		return time.UnixMilli(cur.ClientSentMS).Sub(prevDone) < 500*time.Millisecond
	}
	return cur.at.Sub(prevDone) < 500*time.Millisecond
}

func isDistinctReadOnlyProbe(prev, cur parsedEvent, gapSec float64) bool {
	if gapSec >= 2.0 || prev.CmdHead == cur.CmdHead {
		return false
	}
	if prev.Op == "read_file" || prev.Op == "read" {
		return cur.Op == prev.Op
	}
	fa := strings.Fields(prev.CmdHead)
	return len(fa) > 0 && readOnlyProbeHeads[fa[0]]
}

func computeOutputCap(events []parsedEvent) OutputCapReport {
	var rep OutputCapReport
	for _, ev := range events {
		if ev.Truncated {
			rep.TruncatedCalls++
			rep.TotalSpillBytes += ev.SpillBytes
		}
	}
	return rep
}

func sameRetryHead(a, b string) bool {
	if a == "" || b == "" {
		return false
	}
	if a == b {
		return true
	}
	fa, fb := strings.Fields(a), strings.Fields(b)
	return len(fa) > 0 && len(fb) > 0 && fa[0] == fb[0]
}

func computeFragmentation(bySID map[string][]parsedEvent) FragmentationReport {
	var rep FragmentationReport
	for sid, evs := range bySID {
		if n := maxProbeBurst(evs); n >= 4 {
			rep.ProbeBursts = append(rep.ProbeBursts, BurstItem{SID: sid, Count: n, Kind: "micro_probes"})
		}
		if n := maxJobPollRun(evs); n >= 3 {
			rep.JobPollLoops = append(rep.JobPollLoops, BurstItem{SID: sid, Count: n, Kind: "job_logs_poll"})
		}
	}
	return rep
}

func maxProbeBurst(evs []parsedEvent) int {
	best, run := 0, 0
	for i, ev := range evs {
		if ev.DurMS >= 3000 || (ev.Op != "run-shell" && ev.Op != "run-argv" && ev.Op != "status") {
			run = 0
			continue
		}
		if run == 0 || ev.at.Sub(evs[i-1].at) < 20*time.Second {
			run++
		} else {
			run = 1
		}
		best = max(best, run)
	}
	return best
}

func maxJobPollRun(evs []parsedEvent) int {
	best, run := 0, 0
	for _, ev := range evs {
		if ev.Op == "job-logs" {
			run++
			best = max(best, run)
		} else {
			run = 0
		}
	}
	return best
}

func computeAntiPatterns(events []parsedEvent) []AntiPatternSummary {
	counts := map[string]int{}
	sids := map[string]map[string]bool{}
	record := func(name, sid string) {
		counts[name]++
		if sids[name] == nil {
			sids[name] = map[string]bool{}
		}
		sids[name][sid] = true
	}
	for _, ev := range events {
		seen := map[string]bool{}
		for _, ap := range ev.AntiPatterns {
			seen[ap] = true
			record(ap, ev.SID)
		}
		if ev.LegacyExec && !seen["legacy_exec"] {
			record("legacy_exec", ev.SID)
		}
	}
	var out []AntiPatternSummary
	for name, c := range counts {
		var list []string
		for s := range sids[name] {
			list = append(list, s)
		}
		sort.Strings(list)
		out = append(out, AntiPatternSummary{Name: name, Count: c, Sessions: list})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	return out
}

func computeProgressive(bySID map[string][]parsedEvent) ProgressiveReport {
	var rep ProgressiveReport
	compCalls, compErrs, skipCalls, skipErrs := 0, 0, 0, 0
	for _, evs := range bySID {
		crossIdx := firstCrossNodeIdx(evs)
		if crossIdx < 0 {
			continue
		}
		rep.CrossNodeSessions++
		calls, errs := countSessionCallsAndErrs(evs)
		if hasNodesDocUpTo(evs, crossIdx) {
			rep.CompliantSessions++
			compCalls, compErrs = compCalls+calls, compErrs+errs
		} else {
			rep.SkippedSessions++
			skipCalls, skipErrs = skipCalls+calls, skipErrs+errs
		}
	}
	rep.ComplianceRate = safeRatio(rep.CompliantSessions, rep.CrossNodeSessions)
	rep.CompliantErrorRate = safeRatio(compErrs, compCalls)
	rep.SkippedErrorRate = safeRatio(skipErrs, skipCalls)
	return rep
}

func firstCrossNodeIdx(evs []parsedEvent) int {
	for i, ev := range evs {
		for _, t := range ev.Tools {
			if crossNodeTools[t] {
				return i
			}
		}
	}
	return -1
}

func hasNodesDocUpTo(evs []parsedEvent, limit int) bool {
	for i := 0; i <= limit; i++ {
		for _, doc := range evs[i].ContextDocs {
			if doc == "nodes.md" || strings.HasPrefix(doc, "docs/nodes/") {
				return true
			}
		}
	}
	return false
}

func countSessionCallsAndErrs(evs []parsedEvent) (int, int) {
	errs := 0
	for _, ev := range evs {
		if ev.ExitCode != 0 || ev.HTTPStatus >= 400 {
			errs++
		}
	}
	return len(evs), errs
}

func computeRedundancy(events []parsedEvent, shimsDir string) RedundancyReport {
	opCounts := map[string]int{}
	for _, op := range knownOps {
		opCounts[op] = 0
	}
	toolCounts := map[string]int{}
	for _, ev := range events {
		opCounts[ev.Op]++
		for _, t := range ev.Tools {
			toolCounts[t]++
		}
	}
	var zeroOps []string
	for _, op := range knownOps {
		if opCounts[op] == 0 {
			zeroOps = append(zeroOps, op)
		}
	}
	rep := RedundancyReport{OpCounts: opCounts, ZeroHitOps: zeroOps}
	entries, err := os.ReadDir(strings.TrimSpace(shimsDir))
	if err != nil {
		return rep
	}
	rep.ShimCounts = map[string]int{}
	for _, e := range entries {
		if !e.IsDir() {
			name := e.Name()
			rep.ShimCounts[name] = toolCounts[name]
			if toolCounts[name] == 0 {
				rep.ZeroHitShims = append(rep.ZeroHitShims, name)
			}
		}
	}
	sort.Strings(rep.ZeroHitShims)
	return rep
}
