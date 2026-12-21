package runner

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"sync"
	"time"

	"devd/internal/audit"
	"devd/internal/auth"
	"devd/internal/pathguard"
)

const (
	DefaultRunTimeoutSec = 300
	MaxRunTimeoutSec     = 3600
	HeartbeatInterval    = 10 * time.Second
	TerminationGrace     = 5 * time.Second
)

type Handler struct {
	guard    *pathguard.Guard
	spillDir string
}

func NewHandler(guard *pathguard.Guard) *Handler {
	return NewHandlerWithSpillDir(guard, DefaultSpillDir())
}

func NewHandlerWithSpillDir(guard *pathguard.Guard, spillDir string) *Handler {
	if spillDir == "" {
		spillDir = DefaultSpillDir()
	}
	return &Handler{guard: guard, spillDir: spillDir}
}

func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	var spec Spec
	if err := json.NewDecoder(io.LimitReader(r.Body, 16<<20)).Decode(&spec); err != nil {
		auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", "invalid JSON request body")
		return
	}
	prep, err := PrepareSpec(h.guard, spec, DefaultRunTimeoutSec, MaxRunTimeoutSec)
	if err != nil {
		WriteSpecError(w, err)
		return
	}
	nw := newNDJSONWriter(w)
	emitOut := func(p []byte) {
		nw.write(map[string]any{"event": "stdout", "data_b64": base64.StdEncoding.EncodeToString(p)}, true)
	}
	capBytes, _, _ := resolveOutputCap(spec.MaxOutputBytes)
	outW := newOutputCapWriter(emitOut, capBytes, h.spillDir)
	defer outW.Close()
	errW := chunkWriterFunc(func(p []byte) {
		nw.write(map[string]any{"event": "stderr", "data_b64": base64.StdEncoding.EncodeToString(p)}, true)
	})
	startedAt := time.Now()
	nw.mu.Lock()
	proc, err := StartProcessGroup(prep, outW, errW, false)
	if err != nil {
		nw.mu.Unlock()
		prep.Cleanup()
		auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
		return
	}
	w.Header().Set("Content-Type", "application/x-ndjson")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.WriteHeader(http.StatusOK)
	nw.writeLocked(map[string]any{"event": "started", "pid": proc.PID, "ts_ms": startedAt.UnixMilli()}, true)
	nw.mu.Unlock()

	timedOut, clientGone := waitWithHeartbeatAndTimeout(r.Context(), proc, prep.Timeout, nw)
	if clientGone {
		spillID := outW.SpillID()
		audit.UpdateCallMeta(r.Context(), func(m *audit.CallMeta) {
			m.TermReason = audit.TermCanceled
			if spillID != "" {
				m.SpillID = spillID
			}
		})
		return
	}
	outW.Finish()
	code, termReason, exitSig := proc.ExitInfo(timedOut)
	exitEvent := map[string]any{
		"event":       "exited",
		"exit_code":   code,
		"timed_out":   timedOut,
		"term_reason": termReason,
		"duration_ms": time.Since(startedAt).Milliseconds(),
	}
	if termReason == audit.TermSignal && exitSig > 0 {
		exitEvent["exit_sig"] = exitSig
	}
	if truncated, spillBytes := outW.SpillStats(); truncated {
		exitEvent["truncated"] = true
		exitEvent["spill_bytes"] = spillBytes
		if spillID := outW.SpillID(); spillID != "" {
			exitEvent["spill_id"] = spillID
		}
	}
	nw.write(exitEvent, true)
}

func waitWithHeartbeatAndTimeout(ctx context.Context, proc *Process, timeout time.Duration, nw *ndjsonWriter) (bool, bool) {
	timer := time.NewTimer(timeout)
	defer timer.Stop()
	ticker := time.NewTicker(HeartbeatInterval)
	defer ticker.Stop()

	for {
		select {
		case <-proc.Done():
			return false, false
		case <-timer.C:
			proc.Terminate(TerminationGrace)
			return true, false
		case <-ctx.Done():
			proc.Terminate(TerminationGrace)
			return false, true
		case <-ticker.C:
			if nw.idleDuration() >= HeartbeatInterval-500*time.Millisecond {
				nw.write(map[string]any{"event": "heartbeat", "ts_ms": time.Now().UnixMilli()}, false)
			}
		}
	}
}

func WriteSpecError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, ErrInvalidSpec):
		auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", err.Error())
	case errors.Is(err, pathguard.ErrOutsideRoot):
		auth.WriteError(w, http.StatusForbidden, "ERR_PATH_OUTSIDE_ROOT", err.Error())
	case errors.Is(err, pathguard.ErrProtectedPath):
		auth.WriteError(w, http.StatusForbidden, "ERR_PROTECTED_PATH", err.Error())
	case errors.Is(err, ErrNotFound):
		auth.WriteError(w, http.StatusNotFound, "ERR_NOT_FOUND", err.Error())
	default:
		auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
	}
}

type chunkWriterFunc func([]byte)

func (f chunkWriterFunc) Write(p []byte) (int, error) {
	f(p)
	return len(p), nil
}

type ndjsonWriter struct {
	mu       sync.Mutex
	w        io.Writer
	flusher  http.Flusher
	lastData time.Time
}

func newNDJSONWriter(w http.ResponseWriter) *ndjsonWriter {
	fl, _ := w.(http.Flusher)
	return &ndjsonWriter{w: w, flusher: fl, lastData: time.Now()}
}

func (nw *ndjsonWriter) idleDuration() time.Duration {
	nw.mu.Lock()
	defer nw.mu.Unlock()
	return time.Since(nw.lastData)
}

func (nw *ndjsonWriter) write(event map[string]any, updateActivity bool) {
	nw.mu.Lock()
	defer nw.mu.Unlock()
	nw.writeLocked(event, updateActivity)
}

func (nw *ndjsonWriter) writeLocked(event map[string]any, updateActivity bool) {
	raw, err := json.Marshal(event)
	if err != nil {
		return
	}
	raw = append(raw, '\n')
	if updateActivity {
		nw.lastData = time.Now()
	}
	_, _ = nw.w.Write(raw)
	if nw.flusher != nil {
		nw.flusher.Flush()
	}
}
