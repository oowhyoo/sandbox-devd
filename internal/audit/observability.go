package audit

import (
	"fmt"
	"net"
	"strings"
	"time"
)

type ObservabilityReport struct {
	E2ELatency E2ELatencyReport `json:"e2e_latency"`
	AuthDenied int              `json:"auth_denied"`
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
	return rep
}

func formatObservabilityText(obs ObservabilityReport) string {
	e2e := obs.E2ELatency
	if e2e.Samples == 0 && obs.AuthDenied == 0 {
		return ""
	}
	var b strings.Builder
	b.WriteString("[observability]\n")
	if e2e.Samples == 0 {
		b.WriteString("  e2e_latency: n=0 (n/a)\n")
	} else {
		fmt.Fprintf(&b, "  e2e_latency: n=%d client_p50=%dms client_p95=%dms server_p50=%dms server_p95=%dms dial_p50=%dms dial_p95=%dms\n",
			e2e.Samples, e2e.ClientP50MS, e2e.ClientP95MS, e2e.ServerP50MS, e2e.ServerP95MS, e2e.DialP50MS, e2e.DialP95MS)
	}
	if obs.AuthDenied > 0 {
		fmt.Fprintf(&b, "  auth_denied=%d\n", obs.AuthDenied)
	}
	return b.String()
}
