package main

import (
	"context"
	"crypto/x509"
	"errors"
	"net"
	"net/http"
	"os"
	"strings"
	"time"
)

const (
	hdrErrCat = "X-Devctl-Err-Cat"

	errCatRetiredCmd  = "retired_cmd"
	errCatCLITypo     = "cli_typo"
	errCatCLIUsage    = "cli_usage"
	errCatConfig      = "config"
	errCatDaemonStart = "daemon_start"
	errCatTLS         = "tls"
	errCatProxy       = "proxy"
	errCatTimeout     = "timeout"
	errCatNetwork     = "network"
	errCatUnknown     = "unknown"
)

var validErrCatSet = map[string]bool{
	errCatRetiredCmd:  true,
	errCatCLITypo:     true,
	errCatCLIUsage:    true,
	errCatConfig:      true,
	errCatDaemonStart: true,
	errCatTLS:         true,
	errCatProxy:       true,
	errCatTimeout:     true,
	errCatNetwork:     true,
	errCatUnknown:     true,
}

func isRetiredSubcommand(tok string) bool {
	return tok == "patch" || tok == "read"
}

func classifyTypoErrCat(tok string) string {
	if isRetiredSubcommand(tok) {
		return errCatRetiredCmd
	}
	return errCatCLITypo
}

func classifyFailureErr(err error) string {
	if err == nil {
		return errCatUnknown
	}
	if isTLSError(err) {
		return errCatTLS
	}
	msg := strings.ToLower(err.Error())
	if strings.Contains(msg, "proxyconnect") || strings.Contains(msg, "proxy ") || strings.Contains(msg, "http_proxy") || strings.Contains(msg, "https_proxy") {
		return errCatProxy
	}
	if isTimeoutError(err, msg) {
		return errCatTimeout
	}
	if isNetworkError(err, msg) {
		return errCatNetwork
	}
	return errCatUnknown
}

func isTLSError(err error) bool {
	var ua x509.UnknownAuthorityError
	var ci x509.CertificateInvalidError
	var hn x509.HostnameError
	if errors.As(err, &ua) || errors.As(err, &ci) || errors.As(err, &hn) {
		return true
	}
	msg := strings.ToLower(err.Error())
	return strings.Contains(msg, "tls:") || strings.Contains(msg, "x509:") || strings.Contains(msg, "certificate")
}

func isTimeoutError(err error, msg string) bool {
	if errors.Is(err, context.DeadlineExceeded) {
		return true
	}
	var ne net.Error
	if errors.As(err, &ne) && ne.Timeout() {
		return true
	}
	return strings.Contains(msg, "timeout") || strings.Contains(msg, "timed out") || strings.Contains(msg, "deadline exceeded")
}

func isNetworkError(err error, msg string) bool {
	var opErr *net.OpError
	var dnsErr *net.DNSError
	if errors.As(err, &opErr) || errors.As(err, &dnsErr) {
		return true
	}
	return strings.Contains(msg, "connection refused") ||
		strings.Contains(msg, "connection reset") ||
		strings.Contains(msg, "no such host") ||
		strings.Contains(msg, "network is unreachable") ||
		strings.Contains(msg, "eof")
}

func sanitizeErrCat(cat string) string {
	if validErrCatSet[cat] {
		return cat
	}
	return errCatUnknown
}

func errCatFromResponse(resp *http.Response) string {
	if resp == nil {
		return errCatNetwork
	}
	if raw := strings.TrimSpace(resp.Header.Get(hdrErrCat)); raw != "" {
		return sanitizeErrCat(raw)
	}
	return errCatNetwork
}

func recordClientFailure(op, errCat string) {
	if op == "" {
		op = "unknown"
	}
	meta := currentInvocationMeta()
	durMS := max(int64(0), time.Since(meta.StartedAt).Milliseconds())
	appendTelemetryItem(telemetryItem{
		ID:          newReqID(),
		K:           "failure",
		SID:         detectSessionID(),
		CVer:        clientVersion,
		Tag:         sanitizeMetaVal(strings.TrimSpace(os.Getenv("DEVCTL_TAG")), 64),
		Op:          op,
		ReqID:       currentReqID(),
		ErrCat:      sanitizeErrCat(errCat),
		ClientDurMS: durMS,
		PoolReused:  meta.PoolReused,
		AtMS:        time.Now().UnixMilli(),
	})
}
