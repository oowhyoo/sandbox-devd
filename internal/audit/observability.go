package audit

import (
	"fmt"
	"net"
	"strings"
	"time"
)

type ObservabilityReport struct {
	AuthDenied int `json:"auth_denied"`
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

func computeObservability(events []parsedEvent) ObservabilityReport {
	var rep ObservabilityReport
	for _, ev := range events {
		if ev.RecordKind == RecordKindAuthDenied {
			rep.AuthDenied++
		}
	}
	return rep
}

func formatObservabilityText(obs ObservabilityReport) string {
	if obs.AuthDenied == 0 {
		return ""
	}
	return fmt.Sprintf("[observability] auth_denied=%d\n", obs.AuthDenied)
}
