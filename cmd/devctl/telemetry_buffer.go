package main

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	hdrTelemetry      = "X-Devctl-Telemetry"
	hdrDialMS         = "X-Devctl-Dial-Ms"
	telBufferMaxItems = 50
	telBufferMaxBytes = 16 * 1024
	telHeaderMaxBytes = 8 * 1024
)

var errTelemetrySymlink = errors.New("telemetry path is a symlink")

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

type telemetryBatch struct {
	V     int             `json:"v"`
	Items []telemetryItem `json:"items"`
}

type invocationMeta struct {
	StartedAt  time.Time
	PoolReused bool
	AutoTilde  bool
	CapMode    string
	InputMode  string
}

var (
	invMetaMu sync.Mutex
	invMeta   invocationMeta
)

func resetInvocationState() {
	invMetaMu.Lock()
	invMeta = invocationMeta{StartedAt: time.Now()}
	invMetaMu.Unlock()
	resetInvocationReqID()
}

func currentInvocationMeta() invocationMeta {
	invMetaMu.Lock()
	defer invMetaMu.Unlock()
	if invMeta.StartedAt.IsZero() {
		invMeta.StartedAt = time.Now()
	}
	return invMeta
}

func setInvocationPoolReused(reused bool) {
	invMetaMu.Lock()
	invMeta.PoolReused = reused
	invMetaMu.Unlock()
}

func markInvocationAutoTilde() {
	invMetaMu.Lock()
	invMeta.AutoTilde = true
	invMetaMu.Unlock()
}

func setInvocationCapMode(mode string) {
	invMetaMu.Lock()
	invMeta.CapMode = mode
	invMetaMu.Unlock()
}

func setInvocationInputMode(mode string) {
	invMetaMu.Lock()
	invMeta.InputMode = mode
	invMetaMu.Unlock()
}

func telemetryBufferDir() string {
	if xdg := strings.TrimSpace(os.Getenv("XDG_CACHE_HOME")); xdg != "" {
		return filepath.Join(xdg, "devctl")
	}
	dir, err := os.UserCacheDir()
	if err != nil || strings.TrimSpace(dir) == "" {
		return ""
	}
	return filepath.Join(dir, "devctl")
}

func telemetryBufferPath() string {
	dir := telemetryBufferDir()
	if dir == "" {
		return ""
	}
	return filepath.Join(dir, "telemetry.jsonl")
}

func checkNotSymlink(path string) error {
	info, err := os.Lstat(path)
	if err != nil {
		if os.IsNotExist(err) {
			return nil
		}
		return err
	}
	if info.Mode()&os.ModeSymlink != 0 {
		return errTelemetrySymlink
	}
	return nil
}

func ensureSafeBufferDir(dir string) error {
	if err := checkNotSymlink(dir); err != nil {
		return err
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	return checkNotSymlink(dir)
}

func withTelemetryLock(fn func(bufPath string) error) {
	dir := telemetryBufferDir()
	if dir == "" {
		return
	}
	if err := ensureSafeBufferDir(dir); err != nil {
		return
	}
	bufPath := filepath.Join(dir, "telemetry.jsonl")
	if err := checkNotSymlink(bufPath); err != nil {
		return
	}
	lockPath := filepath.Join(dir, "telemetry.lock")
	unlock, err := acquireTelemetryFileLock(lockPath)
	if err != nil {
		return
	}
	defer unlock()
	_ = fn(bufPath)
}

func readBufferItems(bufPath string) ([]telemetryItem, error) {
	if err := checkNotSymlink(bufPath); err != nil {
		return nil, err
	}
	raw, err := readFileNoFollow(bufPath)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, nil
		}
		return nil, err
	}
	var items []telemetryItem
	for _, line := range bytes.Split(raw, []byte{'\n'}) {
		line = bytes.TrimSpace(line)
		if len(line) == 0 {
			continue
		}
		var it telemetryItem
		if json.Unmarshal(line, &it) == nil && it.ID != "" {
			items = append(items, it)
		}
	}
	return trimBufferItems(items), nil
}

func serializeBufferItems(items []telemetryItem) []byte {
	var buf bytes.Buffer
	for _, it := range items {
		raw, err := json.Marshal(it)
		if err != nil {
			continue
		}
		buf.Write(raw)
		buf.WriteByte('\n')
	}
	return buf.Bytes()
}

func trimBufferItems(items []telemetryItem) []telemetryItem {
	if len(items) > telBufferMaxItems {
		items = append([]telemetryItem(nil), items[len(items)-telBufferMaxItems:]...)
	}
	for len(items) > 0 && len(serializeBufferItems(items)) > telBufferMaxBytes {
		items = items[1:]
	}
	return items
}

func writeBufferItemsAtomic(bufPath string, items []telemetryItem) error {
	if err := checkNotSymlink(bufPath); err != nil {
		return err
	}
	if len(items) == 0 {
		err := os.Remove(bufPath)
		if err != nil && !os.IsNotExist(err) {
			return err
		}
		return nil
	}
	data := serializeBufferItems(trimBufferItems(items))
	tmp, err := os.CreateTemp(filepath.Dir(bufPath), ".telemetry-*")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	ok := false
	defer func() {
		_ = tmp.Close()
		if !ok {
			_ = os.Remove(tmpName)
		}
	}()
	if _, err := tmp.Write(data); err != nil {
		return err
	}
	if err := tmp.Chmod(0o600); err != nil {
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := checkNotSymlink(bufPath); err != nil {
		return err
	}
	if err := os.Rename(tmpName, bufPath); err != nil {
		return err
	}
	ok = true
	return nil
}

func encodeTelemetryHeader(items []telemetryItem) (string, bool) {
	raw, err := json.Marshal(telemetryBatch{V: 1, Items: items})
	if err != nil {
		return "", false
	}
	enc := base64.RawURLEncoding.EncodeToString(raw)
	if len(enc) > telHeaderMaxBytes {
		return "", false
	}
	return enc, true
}

func selectHeaderBatch(items []telemetryItem) (string, []telemetryItem, []telemetryItem) {
	// Prefer newest items fitting within the 8 KiB header cap; keep older remaining items.
	for start := 0; start < len(items); start++ {
		cand := items[start:]
		if enc, ok := encodeTelemetryHeader(cand); ok {
			return enc, cand, items[:start]
		}
	}
	return "", nil, items
}

func claimTelemetryHeader() (string, []telemetryItem) {
	var hdr string
	var claimed []telemetryItem
	withTelemetryLock(func(bufPath string) error {
		items, err := readBufferItems(bufPath)
		if err != nil || len(items) == 0 {
			return err
		}
		var remaining []telemetryItem
		hdr, claimed, remaining = selectHeaderBatch(items)
		if len(claimed) == 0 {
			return nil
		}
		if err := writeBufferItemsAtomic(bufPath, remaining); err != nil {
			hdr = ""
			claimed = nil
			return err
		}
		return nil
	})
	return hdr, claimed
}

func restoreTelemetryItems(items []telemetryItem) {
	if len(items) == 0 {
		return
	}
	withTelemetryLock(func(bufPath string) error {
		existing, _ := readBufferItems(bufPath)
		seen := make(map[string]struct{}, len(existing)+len(items))
		merged := make([]telemetryItem, 0, len(existing)+len(items))
		for _, it := range items {
			seen[it.ID] = struct{}{}
			merged = append(merged, it)
		}
		for _, it := range existing {
			if _, ok := seen[it.ID]; !ok {
				merged = append(merged, it)
			}
		}
		sort.SliceStable(merged, func(i, j int) bool { return merged[i].AtMS < merged[j].AtMS })
		return writeBufferItemsAtomic(bufPath, trimBufferItems(merged))
	})
}

func appendTelemetryItem(item telemetryItem) {
	if item.ID == "" {
		return
	}
	withTelemetryLock(func(bufPath string) error {
		items, _ := readBufferItems(bufPath)
		items = append(items, item)
		return writeBufferItemsAtomic(bufPath, trimBufferItems(items))
	})
}

func attachPiggybackTelemetry(h http.Header) []telemetryItem {
	if h.Get(hdrTelemetry) != "" {
		return nil
	}
	hdr, claimed := claimTelemetryHeader()
	if hdr != "" {
		h.Set(hdrTelemetry, hdr)
	}
	return claimed
}

func settleTelemetryBatch(op string, resp *http.Response, claimed []telemetryItem) (int64, bool) {
	if resp == nil || (resp.StatusCode == http.StatusBadGateway && resp.Header.Get("X-Devctl-Endpoint") == "") {
		restoreTelemetryItems(claimed)
		recordClientFailure(op, errCatFromResponse(resp))
		return 0, false
	}
	if op == "" || isExcludedTelemetryOp(op) {
		return 0, false
	}
	dialMS := int64(0)
	if v := strings.TrimSpace(resp.Header.Get(hdrDialMS)); v != "" {
		if n, err := strconv.ParseInt(v, 10, 64); err == nil && n >= 0 {
			dialMS = n
		}
	}
	return dialMS, true
}

func recordCompletedTiming(op string, dialMS int64) {
	if op == "" || isExcludedTelemetryOp(op) {
		return
	}
	meta := currentInvocationMeta()
	durMS := max(int64(0), time.Since(meta.StartedAt).Milliseconds())
	appendTelemetryItem(telemetryItem{
		ID:          newReqID(),
		K:           "timing",
		SID:         detectSessionID(),
		CVer:        clientVersion,
		Tag:         sanitizeMetaVal(strings.TrimSpace(os.Getenv("DEVCTL_TAG")), 64),
		Op:          op,
		ReqID:       currentReqID(),
		ClientDurMS: durMS,
		DialMS:      dialMS,
		PoolReused:  meta.PoolReused,
		AutoTilde:   meta.AutoTilde,
		CapMode:     meta.CapMode,
		InputMode:   meta.InputMode,
		AtMS:        time.Now().UnixMilli(),
	})
}
