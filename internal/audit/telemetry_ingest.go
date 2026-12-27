package audit

import (
	"encoding/base64"
	"encoding/json"
	"strings"
	"time"
)

const (
	HeaderTelemetry         = "X-Devctl-Telemetry"
	maxTelemetryHeaderBytes = 8 * 1024
	maxTelemetryItems       = 50
	maxTelemetryDurMS       = 24 * 60 * 60 * 1000
	maxTelemetrySkew        = 24 * time.Hour
	maxTelemetryLineBytes   = 4096
	maxSeenTelemetryIDs     = 2048
)

type telemetryBatch struct {
	V     int             `json:"v"`
	Items []telemetryItem `json:"items"`
}

type telemetryItem struct {
	ID          string `json:"id"`
	K           string `json:"k"`
	SID         string `json:"sid,omitempty"`
	CVer        string `json:"cver,omitempty"`
	Tag         string `json:"tag,omitempty"`
	Op          string `json:"op"`
	ReqID       string `json:"req_id,omitempty"`
	ErrCat      string `json:"err_cat,omitempty"`
	ClientDurMS int64  `json:"client_dur_ms"`
	DialMS      int64  `json:"dial_ms,omitempty"`
	PoolReused  bool   `json:"pool_reused,omitempty"`
	AutoTilde   bool   `json:"auto_tilde,omitempty"`
	CapMode     string `json:"cap_mode,omitempty"`
	InputMode   string `json:"input_mode,omitempty"`
	AtMS        int64  `json:"at_ms"`
}

type reqIdentity struct {
	SID  string
	CVer string
	Tag  string
}

var (
	validTelemetryKinds = map[string]string{
		"timing":  RecordKindClientTiming,
		"failure": RecordKindClientFailure,
	}
	validCapModes = map[string]bool{
		"default": true, "unlimited": true, "custom": true,
	}
	validInputModes = map[string]bool{
		"none": true, "stdin": true, "file": true, "inline": true,
	}
	validErrCats = map[string]bool{
		"retired_cmd": true, "cli_typo": true, "cli_usage": true,
		"config": true, "daemon_start": true, "tls": true,
		"proxy": true, "timeout": true, "network": true, "unknown": true,
	}
	validTelemetryOps = map[string]bool{
		"run": true, "run-shell": true, "run-argv": true, "status": true, "push": true, "pull": true,
		"read_file": true, "write_file": true, "edit_file": true,
		"patch": true, "read": true, "edit": true, "write": true,
		"view_file": true, "write_to_file": true, "replace_file_content": true,
		"stat": true, "stats": true,
		"put": true, "get": true, "unknown": true,
	}
)

func decodeTelemetryBatch(raw string) (telemetryBatch, bool) {
	if raw == "" || len(raw) > maxTelemetryHeaderBytes {
		return telemetryBatch{}, false
	}
	data, err := base64.RawURLEncoding.DecodeString(raw)
	if err != nil {
		data, err = base64.URLEncoding.DecodeString(raw)
		if err != nil {
			return telemetryBatch{}, false
		}
	}
	var batch telemetryBatch
	if err := json.Unmarshal(data, &batch); err != nil {
		return telemetryBatch{}, false
	}
	if batch.V != 1 || len(batch.Items) > maxTelemetryItems {
		return telemetryBatch{}, false
	}
	return batch, true
}

func validateTelemetryItem(it telemetryItem, now time.Time) (string, string, bool) {
	id := sanitizeIDToken(it.ID, maxIDTokenLen)
	recordKind, ok := validTelemetryKinds[it.K]
	if id == "" || !ok || !validTelemetryOps[it.Op] {
		return "", "", false
	}
	if it.ClientDurMS < 0 || it.ClientDurMS > maxTelemetryDurMS {
		return "", "", false
	}
	if it.DialMS < 0 || it.DialMS > maxTelemetryDurMS {
		return "", "", false
	}
	if !validTelemetryTimestamp(it.AtMS, now) {
		return "", "", false
	}
	if !validOptionalEnums(it) {
		return "", "", false
	}
	return id, recordKind, true
}

func validTelemetryTimestamp(atMS int64, now time.Time) bool {
	if atMS <= 0 {
		return false
	}
	at := time.UnixMilli(atMS)
	if at.Before(now.Add(-maxTelemetrySkew)) || at.After(now.Add(maxTelemetrySkew)) {
		return false
	}
	return true
}

func validOptionalEnums(it telemetryItem) bool {
	if it.CapMode != "" && !validCapModes[it.CapMode] {
		return false
	}
	if it.InputMode != "" && !validInputModes[it.InputMode] {
		return false
	}
	if it.ErrCat != "" && !validErrCats[it.ErrCat] {
		return false
	}
	return true
}

func (rec *Recorder) markTelemetryIDSeen(id string) bool {
	rec.mu.Lock()
	defer rec.mu.Unlock()
	if rec.seenIDs == nil {
		rec.seenIDs = make(map[string]struct{}, 64)
	}
	if _, exists := rec.seenIDs[id]; exists {
		return false
	}
	if len(rec.seenOrder) >= maxSeenTelemetryIDs {
		oldest := rec.seenOrder[0]
		rec.seenOrder = rec.seenOrder[1:]
		delete(rec.seenIDs, oldest)
	}
	rec.seenIDs[id] = struct{}{}
	rec.seenOrder = append(rec.seenOrder, id)
	return true
}

func sanitizeMetaField(raw string, maxLen int) string {
	var b strings.Builder
	for _, r := range strings.TrimSpace(raw) {
		if r >= 0x21 && r <= 0x7e && r != '&' && r != '=' {
			b.WriteRune(r)
			if b.Len() >= maxLen {
				break
			}
		}
	}
	return b.String()
}

func (rec *Recorder) rememberReqIdentity(reqID string, meta metaInfo) {
	if reqID == "" {
		return
	}
	rec.mu.Lock()
	defer rec.mu.Unlock()
	if rec.reqOrigin == nil {
		rec.reqOrigin = make(map[string]reqIdentity, 64)
	}
	if _, exists := rec.reqOrigin[reqID]; !exists {
		if len(rec.reqOrder) >= maxSeenTelemetryIDs {
			oldest := rec.reqOrder[0]
			rec.reqOrder = rec.reqOrder[1:]
			delete(rec.reqOrigin, oldest)
		}
		rec.reqOrder = append(rec.reqOrder, reqID)
	}
	rec.reqOrigin[reqID] = reqIdentity{SID: meta.SID, CVer: meta.CVer, Tag: meta.Tag}
}

func (rec *Recorder) lookupReqIdentity(reqID string) (reqIdentity, bool) {
	if reqID == "" {
		return reqIdentity{}, false
	}
	rec.mu.Lock()
	defer rec.mu.Unlock()
	orig, ok := rec.reqOrigin[reqID]
	return orig, ok
}

func (rec *Recorder) resolveItemIdentity(it telemetryItem, reqID string, carrier metaInfo) reqIdentity {
	if orig, ok := rec.lookupReqIdentity(reqID); ok {
		return orig
	}
	if itSID := sanitizeMetaField(it.SID, maxIDTokenLen); itSID != "" {
		cver := sanitizeMetaField(it.CVer, maxIDTokenLen)
		if cver == "" {
			cver = carrier.CVer
		}
		return reqIdentity{
			SID:  itSID,
			CVer: cver,
			Tag:  sanitizeMetaField(it.Tag, maxIDTokenLen),
		}
	}
	return reqIdentity{SID: carrier.SID, CVer: carrier.CVer, Tag: carrier.Tag}
}

func (rec *Recorder) ingestTelemetryHeader(raw string, meta metaInfo, now time.Time) {
	batch, ok := decodeTelemetryBatch(raw)
	if !ok {
		return
	}
	for _, it := range batch.Items {
		id, recordKind, valid := validateTelemetryItem(it, now)
		if !valid || !rec.markTelemetryIDSeen(id) {
			continue
		}
		reqID := sanitizeIDToken(it.ReqID, maxIDTokenLen)
		ident := rec.resolveItemIdentity(it, reqID, meta)
		ev := Event{
			TS:          time.UnixMilli(it.AtMS).UTC().Format(time.RFC3339Nano),
			SID:         ident.SID,
			CVer:        ident.CVer,
			SVer:        rec.serverVer,
			Tag:         ident.Tag,
			Op:          it.Op,
			ReqID:       reqID,
			RecordKind:  recordKind,
			ClientDurMS: it.ClientDurMS,
			DialMS:      it.DialMS,
			PoolReused:  it.PoolReused,
			AutoTilde:   it.AutoTilde,
			CapMode:     it.CapMode,
			InputMode:   it.InputMode,
		}
		if recordKind == RecordKindClientFailure {
			ev.ErrCat = it.ErrCat
		}
		rec.appendBoundedTelemetryEvent(ev)
	}
}

func (rec *Recorder) appendBoundedTelemetryEvent(ev Event) {
	line, err := json.Marshal(ev)
	if err != nil {
		return
	}
	line = append(line, '\n')
	if int64(len(line)) > maxTelemetryLineBytes {
		return
	}
	if rec.maxBytes > 0 && int64(len(line)) > rec.maxBytes {
		return
	}
	rec.mu.Lock()
	defer rec.mu.Unlock()
	_ = rec.writeLocked(line)
}

func computeE2ELatency(events, serverEvents []parsedEvent) E2ELatencyReport {
	serverByReqID := make(map[string][]int64, len(serverEvents))
	for _, ev := range serverEvents {
		if ev.ReqID != "" {
			serverByReqID[ev.ReqID] = append(serverByReqID[ev.ReqID], ev.DurMS)
		}
	}
	var clientDurs, dialDurs, matchedServerDurs []int64
	seenReqID := map[string]bool{}
	for _, ev := range events {
		if ev.RecordKind != RecordKindClientTiming {
			continue
		}
		clientDurs = append(clientDurs, ev.ClientDurMS)
		dialDurs = append(dialDurs, ev.DialMS)
		if ev.ReqID != "" && !seenReqID[ev.ReqID] {
			seenReqID[ev.ReqID] = true
			matchedServerDurs = append(matchedServerDurs, serverByReqID[ev.ReqID]...)
		}
	}
	serverDurs := matchedServerDurs
	if len(serverDurs) == 0 {
		serverDurs = make([]int64, 0, len(serverEvents))
		for _, ev := range serverEvents {
			serverDurs = append(serverDurs, ev.DurMS)
		}
	}
	return E2ELatencyReport{
		Samples:       len(clientDurs),
		ClientP50MS:   percentileInt64(clientDurs, 50),
		ClientP95MS:   percentileInt64(clientDurs, 95),
		ServerP50MS:   percentileInt64(serverDurs, 50),
		ServerP95MS:   percentileInt64(serverDurs, 95),
		DialP50MS:     percentileInt64(dialDurs, 50),
		DialP95MS:     percentileInt64(dialDurs, 95),
		ServerSamples: len(serverDurs),
	}
}
