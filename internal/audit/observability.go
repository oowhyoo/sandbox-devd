package audit

import (
	"fmt"
	"net"
	"strings"
	"time"
)

// ObservabilityReport unifies E2E latency, auth denial, primitive quality, and spill readback metrics.
type ObservabilityReport struct {
	E2ELatency     E2ELatencyReport     `json:"e2e_latency"`
	AuthDenied     int                  `json:"auth_denied"`
	SpillReadback  SpillReadbackReport  `json:"spill_readback"`
	EditQuality    EditQualityReport    `json:"edit_quality"`
	ReadPagination ReadPaginationReport `json:"read_pagination"`
	RunTermination RunTerminationReport `json:"run_termination"`
}

func (rec *Recorder) RecordAuthDenied(status int, reason, pathClass, clientIP string) {
	rec.Append(Event{
		TS:         time.Now().UTC().Format(time.RFC3339Nano),
		SVer:       rec.serverVer,
		RecordKind: RecordKindAuthDenied,
		HTTPStatus: status,
		AuthReason: sanitizeAuthReason(reason),
		PathClass:  sanitizePathClass(pathClass),
		ClientIP:   sanitizeClientIP(clientIP),
	})
}

func sanitizeAuthReason(reason string) string {
	switch reason {
	case "server_auth_state", "missing_bearer", "empty_bearer",
		"malformed_token", "bad_signature", "expired_token", "invalid_static":
		return reason
	default:
		return "unknown"
	}
}

func sanitizePathClass(pathClass string) string {
	switch pathClass {
	case "/v1/health", "/v1/client", "/v1/artifacts",
		"/v1/runs", "/v1/jobs", "/v1/write", "/v1/edit", "/v1/read":
		return pathClass
	default:
		return "other"
	}
}

func sanitizeClientIP(raw string) string {
	raw = strings.TrimSpace(raw)
	if raw == "" || strings.ContainsAny(raw, "\r\n\t ") || net.ParseIP(raw) == nil {
		return ""
	}
	return raw
}

func computeObservability(events, serverEvents []parsedEvent) ObservabilityReport {
	rep := ObservabilityReport{
		E2ELatency: computeE2ELatency(events, serverEvents),
	}
	for _, ev := range events {
		if ev.RecordKind == RecordKindAuthDenied {
			rep.AuthDenied++
		}
	}
	populatePrimitiveObservability(&rep, serverEvents)
	return rep
}

func hasObservabilitySignal(obs ObservabilityReport) bool {
	return obs.E2ELatency.Samples > 0 ||
		obs.AuthDenied > 0 ||
		obs.SpillReadback.UniqueSpilledRuns > 0 ||
		obs.SpillReadback.SpillReadbackCalls > 0 ||
		obs.EditQuality.N > 0 ||
		len(obs.EditQuality.WriteFileErrCounts) > 0 ||
		obs.ReadPagination.N > 0 ||
		obs.RunTermination.N > 0
}

func formatObservabilityText(obs ObservabilityReport) string {
	if !hasObservabilitySignal(obs) {
		return ""
	}
	var b strings.Builder
	b.WriteString("[observability]\n")
	e2e := obs.E2ELatency
	if e2e.Samples == 0 {
		b.WriteString("  e2e_latency: n=0 (n/a)\n")
	} else {
		fmt.Fprintf(&b, "  e2e_latency: n=%d client_p50=%dms client_p95=%dms server_p50=%dms server_p95=%dms dial_p50=%dms dial_p95=%dms\n",
			e2e.Samples, e2e.ClientP50MS, e2e.ClientP95MS, e2e.ServerP50MS, e2e.ServerP95MS, e2e.DialP50MS, e2e.DialP95MS)
	}
	if obs.AuthDenied > 0 {
		fmt.Fprintf(&b, "  auth_denied=%d\n", obs.AuthDenied)
	}
	sr := obs.SpillReadback
	if sr.UniqueSpilledRuns > 0 || sr.SpillReadbackCalls > 0 {
		if sr.UniqueSpilledRuns == 0 {
			fmt.Fprintf(&b, "  spill_readback=n/a (0/0, n=0) calls=%d\n", sr.SpillReadbackCalls)
		} else {
			fmt.Fprintf(&b, "  spill_readback=%.0f%% (%d/%d, n=%d) calls=%d\n",
				sr.Rate*100, sr.UniqueSpilledReadBack, sr.UniqueSpilledRuns, sr.UniqueSpilledRuns, sr.SpillReadbackCalls)
		}
	}
	eq := obs.EditQuality
	if eq.N > 0 {
		fmt.Fprintf(&b, "  edit_quality=t1:%d t2:%d t3:%d t4:%d file_err=%s n=%d\n",
			eq.TierCounts["1"], eq.TierCounts["2"], eq.TierCounts["3"], eq.TierCounts["4"],
			formatSortedCounts(eq.FileErrCounts), eq.N)
	}
	return b.String()
}
