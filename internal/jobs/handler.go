package jobs

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strconv"

	"devd/internal/auth"
	"devd/internal/runner"
)

type Handler struct {
	mgr *Manager
}

func NewHandler(mgr *Manager) *Handler {
	return &Handler{mgr: mgr}
}

func (h *Handler) HandleCreate(w http.ResponseWriter, r *http.Request) {
	var spec runner.Spec
	if err := json.NewDecoder(io.LimitReader(r.Body, 16<<20)).Decode(&spec); err != nil {
		auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", "invalid JSON request body")
		return
	}
	meta, err := h.mgr.Start(spec)
	if err != nil {
		runner.WriteSpecError(w, err)
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(http.StatusCreated)
	_ = json.NewEncoder(w).Encode(map[string]any{
		"ok":            true,
		"job_id":        meta.JobID,
		"pid":           meta.PID,
		"state":         meta.State,
		"created_at_ms": meta.CreatedAtMs,
	})
}

func (h *Handler) HandleList(w http.ResponseWriter, _ *http.Request) {
	list := h.mgr.List()
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(map[string]any{
		"ok":   true,
		"jobs": list,
	})
}

func (h *Handler) HandleGet(w http.ResponseWriter, r *http.Request) {
	jobID := r.PathValue("job_id")
	q := r.URL.Query()
	outOff, ok1 := parseNonNegInt64(q.Get("stdout_offset"), 0)
	errOff, ok2 := parseNonNegInt64(q.Get("stderr_offset"), 0)
	maxBytes, ok3 := parseNonNegInt64(q.Get("max_bytes"), DefaultMaxLogReadBytes)
	if !ok1 || !ok2 || !ok3 {
		auth.WriteError(w, http.StatusBadRequest, "ERR_INVALID_SPEC", "invalid offset or max_bytes query parameter")
		return
	}
	slice, err := h.mgr.ReadJob(jobID, outOff, errOff, maxBytes)
	if err != nil {
		if errors.Is(err, ErrJobNotFound) {
			auth.WriteError(w, http.StatusNotFound, "ERR_NOT_FOUND", "job not found")
			return
		}
		auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(map[string]any{
		"ok":                 true,
		"job_id":             slice.Meta.JobID,
		"label":              slice.Meta.Label,
		"state":              slice.Meta.State,
		"pid":                slice.Meta.PID,
		"exit_code":          slice.Meta.ExitCode,
		"timed_out":          slice.Meta.TimedOut,
		"duration_ms":        slice.Meta.DurationMs,
		"stdout_b64":         encodeOptionalB64(slice.Stdout),
		"next_stdout_offset": slice.NextStdout,
		"stderr_b64":         encodeOptionalB64(slice.Stderr),
		"next_stderr_offset": slice.NextStderr,
	})
}

func (h *Handler) HandleCancel(w http.ResponseWriter, r *http.Request) {
	jobID := r.PathValue("job_id")
	meta, err := h.mgr.Cancel(jobID)
	if err != nil {
		if errors.Is(err, ErrJobNotFound) {
			auth.WriteError(w, http.StatusNotFound, "ERR_NOT_FOUND", "job not found")
			return
		}
		auth.WriteError(w, http.StatusInternalServerError, "ERR_INTERNAL", err.Error())
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(map[string]any{
		"ok":     true,
		"job_id": meta.JobID,
		"state":  meta.State,
	})
}

func parseNonNegInt64(raw string, defVal int64) (int64, bool) {
	if raw == "" {
		return defVal, true
	}
	v, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || v < 0 {
		return 0, false
	}
	return v, true
}

func encodeOptionalB64(b []byte) string {
	if len(b) == 0 {
		return ""
	}
	return base64.StdEncoding.EncodeToString(b)
}
