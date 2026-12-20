package patch

import (
	"encoding/json"
	"errors"
	"net/http"
	"strconv"

	"devd/internal/pathguard"
)

const maxPatchRequestBytes = 4 << 20

// Handler serves POST /v1/patch, POST /v1/write, POST /v1/edit, and GET /v1/read endpoints.
type Handler struct {
	guard    *pathguard.Guard
	locker   *PerPathLocker
	spillDir string
}

// NewHandler creates a Handler protected by guard with per-path write locking.
func NewHandler(guard *pathguard.Guard) *Handler {
	return &Handler{guard: guard, locker: NewPerPathLocker()}
}

// NewHandlerWithSpillDir creates a Handler that allows read-only GET /v1/read
// access to devd-managed spill files inside spillDir.
func NewHandlerWithSpillDir(guard *pathguard.Guard, spillDir string) *Handler {
	return &Handler{guard: guard, locker: NewPerPathLocker(), spillDir: spillDir}
}

type patchRequest struct {
	CWD    string `json:"cwd"`
	Patch  string `json:"patch"`
	DryRun bool   `json:"dry_run"`
}

func (h *Handler) HandlePatch(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, maxPatchRequestBytes)
	var req patchRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSONError(w, http.StatusBadRequest, "invalid json body: "+err.Error())
		return
	}
	res, err := Apply(h.guard, req.CWD, req.Patch, req.DryRun)
	if err != nil {
		writeApplyError(w, err)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(res)
}

func (h *Handler) HandleWrite(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, maxPatchRequestBytes)
	var req WriteOptions
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSONError(w, http.StatusBadRequest, "invalid json body: "+err.Error())
		return
	}
	res, err := WriteFile(h.guard, h.locker, req)
	if err != nil {
		writeApplyError(w, err)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(res)
}

func (h *Handler) HandleEdit(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, maxPatchRequestBytes)
	var req EditOptions
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeJSONError(w, http.StatusBadRequest, "invalid json body: "+err.Error())
		return
	}
	res, err := EditFile(h.guard, h.locker, req)
	if err != nil {
		writeApplyError(w, err)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(res)
}

func (h *Handler) HandleRead(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	rawPath := q.Get("path")
	cwd := q.Get("cwd")
	start, _ := strconv.Atoi(q.Get("start"))
	end, _ := strconv.Atoi(q.Get("end"))
	var offset int64
	if rawOffset := q.Get("offset"); rawOffset != "" {
		parsed, err := strconv.ParseInt(rawOffset, 10, 64)
		if err != nil || parsed < 0 {
			writeJSONError(w, http.StatusBadRequest, "invalid offset query parameter")
			return
		}
		offset = parsed
	}
	numbered := q.Get("numbered") != "0"

	res, err := ReadSlice(h.guard, ReadOptions{
		CWD:      cwd,
		Path:     rawPath,
		Start:    start,
		End:      end,
		Offset:   offset,
		Numbered: numbered,
		SpillDir: h.spillDir,
	})
	if err != nil {
		writeApplyError(w, err)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(res)
}

func writeApplyError(w http.ResponseWriter, err error) {
	var ae *ApplyError
	if !errors.As(err, &ae) {
		writeJSONError(w, http.StatusInternalServerError, err.Error())
		return
	}
	switch ae.Kind {
	case ErrKindForbidden:
		writeJSONError(w, http.StatusForbidden, ae.Error())
	case ErrKindNotFound:
		writeJSONError(w, http.StatusNotFound, ae.Error())
	case ErrKindParse:
		writeJSONError(w, http.StatusBadRequest, ae.Error())
	case ErrKindConflict:
		writeJSONError(w, http.StatusConflict, ae.Error())
	case ErrKindMatch:
		writeMatchError(w, ae.Err)
	default:
		writeJSONError(w, http.StatusInternalServerError, ae.Error())
	}
}

func writeMatchError(w http.ResponseWriter, err error) {
	if errors.Is(err, ErrBinaryFile) {
		writeJSONError(w, http.StatusUnsupportedMediaType, err.Error())
		return
	}
	var mm *EditMismatchError
	if errors.As(err, &mm) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnprocessableEntity)
		_ = json.NewEncoder(w).Encode(map[string]any{
			"error":              mm.Msg,
			"nearest_start_line": mm.NearestStartLine,
			"nearest_snippet":    mm.NearestSnippet,
		})
		return
	}
	writeJSONError(w, http.StatusUnprocessableEntity, err.Error())
}

func writeJSONError(w http.ResponseWriter, code int, msg string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(map[string]string{"error": msg})
}
