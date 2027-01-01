package audit

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	HeaderMeta              = "X-Devctl-Meta"
	HeaderReqID             = "X-Devctl-Req-Id"
	RecordKindClientTiming  = "client_timing"
	RecordKindClientFailure = "client_failure"
	RecordKindAuthDenied    = "auth_denied"
	defaultMaxBytes         = 10 * 1024 * 1024
	maxBackups              = 4
	maxCmdHeadRunes         = 160
	maxErrSummaryRunes      = 200
	maxErrCaptureBytes      = 4096
	maxPeekBody             = 256 * 1024
	maxIDTokenLen           = 64
)

type Event struct {
	TS             string   `json:"ts"`
	SID            string   `json:"sid"`
	Seq            int      `json:"seq"`
	CVer           string   `json:"cver"`
	SVer           string   `json:"sver"`
	Tag            string   `json:"tag,omitempty"`
	EP             string   `json:"ep,omitempty"`
	Retries        int      `json:"retries"`
	Op             string   `json:"op"`
	LegacyExec     bool     `json:"legacy_exec,omitempty"`
	CWD            string   `json:"cwd,omitempty"`
	CmdHead        string   `json:"cmd_head,omitempty"`
	Tools          []string `json:"tools,omitempty"`
	ContextDocs    []string `json:"context_docs,omitempty"`
	AntiPatterns   []string `json:"anti_patterns,omitempty"`
	HTTPStatus     int      `json:"http_status"`
	ExitCode       int      `json:"exit_code"`
	DurMS          int64    `json:"dur_ms"`
	ReqBytes       int64    `json:"req_bytes"`
	OutBytes       int64    `json:"out_bytes"`
	ErrBytes       int64    `json:"err_bytes"`
	Truncated      bool     `json:"truncated,omitempty"`
	SpillBytes     int64    `json:"spill_bytes,omitempty"`
	Err            string   `json:"err,omitempty"`
	ReqID          string   `json:"req_id,omitempty"`
	RecordKind     string   `json:"record_kind,omitempty"`
	ClientSentMS   int64    `json:"client_sent_ms,omitempty"`
	BatchID        string   `json:"batch_id,omitempty"`
	ClientDurMS    int64    `json:"client_dur_ms,omitempty"`
	DialMS         int64    `json:"dial_ms,omitempty"`
	ErrCat         string   `json:"err_cat,omitempty"`
	AuthReason     string   `json:"auth_reason,omitempty"`
	PathClass      string   `json:"path_class,omitempty"`
	ClientIP       string   `json:"client_ip,omitempty"`
	PoolReused     bool     `json:"pool_reused,omitempty"`
	AutoTilde      bool     `json:"auto_tilde,omitempty"`
	CapMode        string   `json:"cap_mode,omitempty"`
	InputMode      string   `json:"input_mode,omitempty"`
	MatchTier      int      `json:"match_tier,omitempty"`
	FileErr        string   `json:"file_err,omitempty"`
	ReadLines      int      `json:"read_lines,omitempty"`
	ReadBytes      int64    `json:"read_bytes,omitempty"`
	SliceTruncated bool     `json:"slice_truncated,omitempty"`
	ContinueMode   string   `json:"continue_mode,omitempty"`
	SpillReadback  bool     `json:"spill_readback,omitempty"`
	SpillID        string   `json:"spill_id,omitempty"`
	TermReason     string   `json:"term_reason,omitempty"`
	ExitSig        int      `json:"exit_sig,omitempty"`
}

type metaInfo struct {
	SID          string
	Seq          int
	CVer         string
	Op           string
	Tag          string
	EP           string
	Retries      int
	LegacyExec   bool
	ClientSentMS int64
	BatchID      string
}

type Recorder struct {
	path      string
	serverVer string
	maxBytes  int64
	mu        sync.Mutex
	lastWarn  time.Time
	seenIDs   map[string]struct{}
	seenOrder []string
	reqOrigin map[string]reqIdentity
	reqOrder  []string
}

func DefaultLogPath() string {
	if env := strings.TrimSpace(os.Getenv("DEVD_AUDIT_LOG")); env != "" {
		return env
	}
	if runtime.GOOS == "windows" {
		if base := strings.TrimSpace(os.Getenv("LOCALAPPDATA")); base != "" {
			return filepath.Join(base, "devd", "audit.jsonl")
		}
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		home = os.TempDir()
	}
	return filepath.Join(home, ".local", "share", "devd", "audit.jsonl")
}

func NewRecorder(path, serverVer string) *Recorder {
	maxB := int64(defaultMaxBytes)
	if raw := strings.TrimSpace(os.Getenv("DEVD_AUDIT_MAX_BYTES")); raw != "" {
		if n, err := strconv.ParseInt(raw, 10, 64); err == nil && n > 0 {
			maxB = n
		}
	}
	return &Recorder{
		path:      path,
		serverVer: serverVer,
		maxBytes:  maxB,
	}
}

func (rec *Recorder) Middleware(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		meta := parseMeta(r.Header.Get(HeaderMeta), r)
		if shouldSkipAudit(r, meta) {
			next.ServeHTTP(w, r)
			return
		}
		acceptedAt := time.Now()
		reqID := sanitizeIDToken(r.Header.Get(HeaderReqID), maxIDTokenLen)
		rec.rememberReqIdentity(reqID, meta)
		rec.ingestTelemetryHeader(r.Header.Get(HeaderTelemetry), meta, acceptedAt)
		ev := Event{
			TS:           acceptedAt.UTC().Format(time.RFC3339Nano),
			SID:          meta.SID,
			Seq:          meta.Seq,
			CVer:         meta.CVer,
			SVer:         rec.serverVer,
			Tag:          meta.Tag,
			EP:           meta.EP,
			Retries:      meta.Retries,
			Op:           meta.Op,
			LegacyExec:   meta.LegacyExec,
			ReqID:        reqID,
			ClientSentMS: meta.ClientSentMS,
			BatchID:      meta.BatchID,
		}
		inspectRequest(r, &ev)
		metaBox := &callMetaBox{}
		r = r.WithContext(withCallMetaBox(r.Context(), metaBox))
		execStart := time.Now()
		capW := newCaptureWriter(w, r.URL.Path == "/v1/runs")
		next.ServeHTTP(capW, r)
		capW.finalize(&ev)
		metaBox.applyTo(&ev)
		ev.DurMS = time.Since(execStart).Milliseconds()
		if shouldSkipPostAudit(r, ev) {
			return
		}
		rec.Append(ev)
	})
}

func shouldSkipAudit(r *http.Request, meta metaInfo) bool {
	if r.Method == http.MethodGet && r.URL.Path == "/v1/health" && meta.Op != "status" {
		return true
	}
	if r.Method == http.MethodGet && r.URL.Path == "/v1/client" && meta.Op == "" {
		return true
	}
	return false
}

func shouldSkipPostAudit(r *http.Request, ev Event) bool {
	if ev.Op == "read_file" && ev.HTTPStatus == http.StatusNotFound && r.URL.Query().Get("wait_poll") == "1" {
		return true
	}
	if ev.HTTPStatus != http.StatusOK || ev.ExitCode != 0 || ev.Retries != 0 {
		return false
	}
	if ev.Op == "job-logs-poll" || ev.Op == "job-wait-poll" {
		return true
	}
	if ev.Op == "job-logs" || ev.Op == "job-wait" {
		q := r.URL.Query()
		if hasNonZeroOffset(q.Get("stdout_offset")) || hasNonZeroOffset(q.Get("stderr_offset")) {
			return true
		}
	}
	return false
}

func hasNonZeroOffset(raw string) bool {
	return raw != "" && raw != "0"
}

func parseMeta(raw string, r *http.Request) metaInfo {
	m := metaInfo{SID: "unknown", CVer: "legacy"}
	if vals, err := url.ParseQuery(raw); err == nil && raw != "" {
		applyMetaValues(&m, vals)
	}
	if m.Op == "" {
		m.Op = inferOp(r.Method, r.URL.Path)
	}
	return m
}

func applyMetaValues(m *metaInfo, vals url.Values) {
	if v := vals.Get("sid"); v != "" {
		m.SID = v
	}
	if v := vals.Get("cver"); v != "" {
		m.CVer = v
	}
	m.Op = vals.Get("op")
	m.Tag = vals.Get("tag")
	m.EP = vals.Get("ep")
	m.LegacyExec = vals.Get("legacy_exec") == "1"
	if n, err := strconv.Atoi(vals.Get("seq")); err == nil {
		m.Seq = n
	}
	if n, err := strconv.Atoi(vals.Get("retries")); err == nil {
		m.Retries = n
	}
	if n, err := strconv.ParseInt(vals.Get("client_sent_ms"), 10, 64); err == nil && n > 0 {
		m.ClientSentMS = n
	}
	m.BatchID = sanitizeIDToken(vals.Get("batch_id"), maxIDTokenLen)
}

func sanitizeIDToken(raw string, maxLen int) string {
	var b strings.Builder
	for _, r := range strings.TrimSpace(raw) {
		isAlnum := (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9')
		if isAlnum || r == '-' || r == '_' || r == '.' || r == ':' {
			b.WriteRune(r)
			if b.Len() >= maxLen {
				break
			}
		}
	}
	return b.String()
}

func inferOp(method, p string) string {
	switch {
	case method == http.MethodPost && p == "/v1/runs":
		return "run-shell"
	case method == http.MethodPut && p == "/v1/artifacts":
		return "push"
	case method == http.MethodGet && p == "/v1/artifacts":
		return "pull"
	case method == http.MethodPost && p == "/v1/jobs":
		return "job-start"
	case method == http.MethodGet && p == "/v1/jobs":
		return "job-list"
	case method == http.MethodGet && strings.HasPrefix(p, "/v1/jobs/"):
		return "job-logs"
	case method == http.MethodDelete && strings.HasPrefix(p, "/v1/jobs/"):
		return "job-cancel"
	case method == http.MethodPost && p == "/v1/write":
		return "write_file"
	case method == http.MethodPost && p == "/v1/edit":
		return "edit_file"
	case method == http.MethodGet && p == "/v1/read":
		return "read_file"
	default:
		return ""
	}
}

func (rec *Recorder) Append(ev Event) {
	line, err := json.Marshal(ev)
	if err != nil {
		return
	}
	line = append(line, '\n')
	rec.mu.Lock()
	defer rec.mu.Unlock()
	if err := rec.writeLocked(line); err != nil {
		rec.warnLocked(err)
	}
}

func (rec *Recorder) writeLocked(line []byte) error {
	dir := filepath.Dir(rec.path)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	if info, err := os.Stat(rec.path); err == nil && info.Size()+int64(len(line)) > rec.maxBytes {
		rec.rotateLocked()
	}
	f, err := os.OpenFile(rec.path, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		return err
	}
	defer f.Close()
	_, err = f.Write(line)
	return err
}

func (rec *Recorder) rotateLocked() {
	for i := maxBackups - 1; i >= 1; i-- {
		src := fmt.Sprintf("%s.%d", rec.path, i)
		dst := fmt.Sprintf("%s.%d", rec.path, i+1)
		_ = os.Rename(src, dst)
	}
	_ = os.Rename(rec.path, rec.path+".1")
}

func (rec *Recorder) warnLocked(err error) {
	if time.Since(rec.lastWarn) < time.Minute {
		return
	}
	rec.lastWarn = time.Now()
	fmt.Fprintf(os.Stderr, "devd audit warning: %v\n", err)
}

var (
	reContextDoc = regexp.MustCompile(`\b(AGENTS\.md|ARCHITECTURE\.md|GLOSSARY\.md|nodes\.md|docs/nodes/[A-Za-z0-9._/-]+\.md)\b`)
	reRawSSHPS   = regexp.MustCompile(`\bssh\b[^\n]*(powershell|pwsh)`)
	reRawRmRF    = regexp.MustCompile(`\brm\s+-[a-zA-Z]*r[a-zA-Z]*f|\brm\s+-[a-zA-Z]*f[a-zA-Z]*r`)
	reDotenv     = regexp.MustCompile(`(^|[\s/"'(])\.env(\.[A-Za-z0-9_-]+)?($|[\s/"')])`)
)

func truncateRunes(s string, maxLen int) string {
	r := []rune(s)
	if len(r) <= maxLen {
		return s
	}
	return string(r[:maxLen])
}

var postBodyInspectors = map[string]func(*http.Request, *Event){
	"/v1/write": inspectWriteRequest,
	"/v1/edit":  inspectEditRequest,
}

func inspectRequest(r *http.Request, ev *Event) {
	if r.ContentLength > 0 {
		ev.ReqBytes = r.ContentLength
	}
	if r.URL.Path == "/v1/artifacts" || r.URL.Path == "/v1/read" {
		ev.CmdHead = truncateRunes(RedactText(r.URL.Query().Get("path")), maxCmdHeadRunes)
		return
	}
	if r.Method != http.MethodPost {
		return
	}
	if fn, ok := postBodyInspectors[r.URL.Path]; ok {
		fn(r, ev)
		return
	}
	if r.URL.Path != "/v1/runs" && r.URL.Path != "/v1/jobs" {
		return
	}
	inspectTaskBody(r, ev)
}

func inspectTaskBody(r *http.Request, ev *Event) {
	if r.Body == nil || r.ContentLength > maxPeekBody {
		return
	}
	raw, err := io.ReadAll(io.LimitReader(r.Body, maxPeekBody+1))
	if err != nil {
		return
	}
	r.Body = io.NopCloser(bytes.NewReader(raw))
	ev.ReqBytes = int64(len(raw))
	if len(raw) > maxPeekBody {
		return
	}
	parseTaskSummary(raw, ev)
}

func parseTaskSummary(raw []byte, ev *Event) {
	var spec struct {
		Argv  []string `json:"argv"`
		Shell string   `json:"shell"`
		CWD   string   `json:"cwd"`
	}
	if json.Unmarshal(raw, &spec) != nil {
		return
	}
	ev.CWD = spec.CWD
	fullText := spec.Shell
	if len(spec.Argv) > 0 {
		fullText = strings.Join(spec.Argv, " ")
	}
	ev.CmdHead = extractCmdHead(fullText)
	ev.Tools = extractTools(spec.Argv, spec.Shell)
	ev.ContextDocs = extractContextDocs(fullText)
	ev.AntiPatterns = detectAntiPatterns(fullText, ev.LegacyExec)
}

func extractCmdHead(text string) string {
	for _, line := range strings.Split(text, "\n") {
		t := strings.TrimSpace(line)
		if t == "" || strings.HasPrefix(t, "#") {
			continue
		}
		return truncateRunes(RedactText(t), maxCmdHeadRunes)
	}
	return ""
}

var ignoredShellTools = map[string]bool{
	"set": true, "if": true, "then": true, "else": true, "elif": true, "fi": true,
	"for": true, "do": true, "done": true, "while": true, "until": true,
	"case": true, "esac": true, "in": true, "export": true, "local": true,
	"readonly": true, "unset": true, "return": true, "exit": true,
	"true": true, "false": true, "{": true, "}": true, "[": true, "[[": true, "(": true,
}

func extractTools(argv []string, shell string) []string {
	seen := map[string]bool{}
	var out []string
	add := func(tok string) {
		tok = filepath.Base(strings.Trim(tok, `"'`))
		if tok == "" || tok == "." || tok == "/" || ignoredShellTools[tok] || seen[tok] || len(out) >= 5 {
			return
		}
		seen[tok] = true
		out = append(out, tok)
	}
	if len(argv) > 0 {
		add(argv[0])
		return out
	}
	heredocEnd := ""
	for _, line := range strings.Split(shell, "\n") {
		t := strings.TrimSpace(line)
		if heredocEnd != "" {
			if t == heredocEnd {
				heredocEnd = ""
			}
			continue
		}
		if t == "" || strings.HasPrefix(t, "#") {
			continue
		}
		addLineFirstTool(t, add)
		heredocEnd = detectHeredocEnd(t)
		if len(out) >= 5 {
			break
		}
	}
	return out
}

func addLineFirstTool(line string, add func(string)) {
	for _, f := range strings.Fields(line) {
		if strings.Contains(f, "=") && !strings.HasPrefix(f, "-") {
			continue
		}
		add(f)
		return
	}
}

func detectHeredocEnd(line string) string {
	idx := strings.Index(line, "<<")
	if idx < 0 || strings.HasPrefix(line[idx:], "<<<") {
		return ""
	}
	rest := strings.TrimSpace(strings.TrimPrefix(line[idx+2:], "-"))
	fields := strings.Fields(rest)
	if len(fields) == 0 {
		return ""
	}
	return strings.Trim(fields[0], `"'`)
}

func extractContextDocs(text string) []string {
	matches := reContextDoc.FindAllString(text, -1)
	seen := map[string]bool{}
	var out []string
	for _, m := range matches {
		if !seen[m] {
			seen[m] = true
			out = append(out, m)
		}
	}
	return out
}

func detectAntiPatterns(text string, legacyExec bool) []string {
	var out []string
	if legacyExec {
		out = append(out, "legacy_exec")
	}
	if reRawSSHPS.MatchString(text) {
		out = append(out, "raw_ssh_powershell")
	}
	if reRawRmRF.MatchString(text) {
		out = append(out, "raw_rm_rf")
	}
	if reDotenv.MatchString(text) {
		out = append(out, "dotenv_touch")
	}
	return out
}
