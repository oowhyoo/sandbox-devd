package audit

import (
	"bufio"
	"bytes"
	"encoding/base64"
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
	HeaderMeta      = "X-Devctl-Meta"
	defaultMaxBytes = 10 * 1024 * 1024
	maxBackups      = 4
	maxCmdHeadRunes = 160
	maxPeekBody     = 256 * 1024
)

type Event struct {
	TS           string   `json:"ts"`
	SID          string   `json:"sid"`
	Seq          int      `json:"seq"`
	CVer         string   `json:"cver"`
	SVer         string   `json:"sver"`
	Tag          string   `json:"tag,omitempty"`
	EP           string   `json:"ep,omitempty"`
	Retries      int      `json:"retries"`
	Op           string   `json:"op"`
	LegacyExec   bool     `json:"legacy_exec,omitempty"`
	CWD          string   `json:"cwd,omitempty"`
	CmdHead      string   `json:"cmd_head,omitempty"`
	Tools        []string `json:"tools,omitempty"`
	ContextDocs  []string `json:"context_docs,omitempty"`
	AntiPatterns []string `json:"anti_patterns,omitempty"`
	HTTPStatus   int      `json:"http_status"`
	ExitCode     int      `json:"exit_code"`
	DurMS        int64    `json:"dur_ms"`
	ReqBytes     int64    `json:"req_bytes"`
	OutBytes     int64    `json:"out_bytes"`
	ErrBytes     int64    `json:"err_bytes"`
}

type metaInfo struct {
	SID        string
	Seq        int
	CVer       string
	Op         string
	Tag        string
	EP         string
	Retries    int
	LegacyExec bool
}

type Recorder struct {
	path      string
	serverVer string
	maxBytes  int64
	mu        sync.Mutex
	lastWarn  time.Time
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
		start := time.Now()
		ev := Event{
			TS:         start.UTC().Format(time.RFC3339Nano),
			SID:        meta.SID,
			Seq:        meta.Seq,
			CVer:       meta.CVer,
			SVer:       rec.serverVer,
			Tag:        meta.Tag,
			EP:         meta.EP,
			Retries:    meta.Retries,
			Op:         meta.Op,
			LegacyExec: meta.LegacyExec,
		}
		inspectRequest(r, &ev)
		capW := newCaptureWriter(w, r.URL.Path == "/v1/runs")
		next.ServeHTTP(capW, r)
		capW.finalize(&ev)
		ev.DurMS = time.Since(start).Milliseconds()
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
	case method == http.MethodPost && p == "/v1/patch":
		return "patch"
	case method == http.MethodGet && p == "/v1/read":
		return "read"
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
	reSecretBearer = regexp.MustCompile(`(?i)\bBearer\s+\S+`)
	reSecretDevd   = regexp.MustCompile(`\b(dvk1_[0-9a-fA-F]+|dvt1\.[A-Za-z0-9._-]+)`)
	reSecretKV     = regexp.MustCompile(`(?i)\b([A-Za-z0-9_]*(?:token|api_?key|secret|password|passwd|pwd))\s*([:=])\s*['"]?[^\s'"]+['"]?`)
	reContextDoc   = regexp.MustCompile(`\b(AGENTS\.md|ARCHITECTURE\.md|GLOSSARY\.md|nodes\.md|docs/nodes/[A-Za-z0-9._-]+\.md)\b`)
	reRawSSHPS     = regexp.MustCompile(`\bssh\b[^\n]*(powershell|pwsh)`)
	reRawRmRF      = regexp.MustCompile(`\brm\s+-[a-zA-Z]*r[a-zA-Z]*f|\brm\s+-[a-zA-Z]*f[a-zA-Z]*r`)
	reDotenv       = regexp.MustCompile(`(^|[\s/"'(])\.env(\.[A-Za-z0-9_-]+)?($|[\s/"')])`)
)

func RedactText(s string) string {
	s = reSecretBearer.ReplaceAllString(s, "Bearer [REDACTED]")
	s = reSecretDevd.ReplaceAllString(s, "[REDACTED]")
	s = reSecretKV.ReplaceAllString(s, "${1}${2}[REDACTED]")
	return s
}

func truncateRunes(s string, maxLen int) string {
	r := []rune(s)
	if len(r) <= maxLen {
		return s
	}
	return string(r[:maxLen])
}

func inspectRequest(r *http.Request, ev *Event) {
	if r.ContentLength > 0 {
		ev.ReqBytes = r.ContentLength
	}
	if r.URL.Path == "/v1/artifacts" || r.URL.Path == "/v1/read" {
		ev.CmdHead = truncateRunes(RedactText(r.URL.Query().Get("path")), maxCmdHeadRunes)
		return
	}
	if r.Method == http.MethodPost && r.URL.Path == "/v1/patch" {
		inspectPatchRequest(r, ev)
		return
	}
	if r.Method != http.MethodPost || (r.URL.Path != "/v1/runs" && r.URL.Path != "/v1/jobs") {
		return
	}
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

func extractTools(argv []string, shell string) []string {
	seen := map[string]bool{}
	var out []string
	add := func(tok string) {
		tok = filepath.Base(strings.Trim(tok, `"'`))
		if tok == "" || tok == "." || tok == "/" || seen[tok] || len(out) >= 5 {
			return
		}
		seen[tok] = true
		out = append(out, tok)
	}
	if len(argv) > 0 {
		add(argv[0])
		return out
	}
	for _, line := range strings.Split(shell, "\n") {
		t := strings.TrimSpace(line)
		if t == "" || strings.HasPrefix(t, "#") {
			continue
		}
		fields := strings.Fields(t)
		for _, f := range fields {
			if strings.Contains(f, "=") && !strings.HasPrefix(f, "-") {
				continue
			}
			add(f)
			break
		}
		if len(out) >= 5 {
			break
		}
	}
	return out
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

type captureWriter struct {
	w        http.ResponseWriter
	status   int
	isNDJSON bool
	outBytes int64
	errBytes int64
	exitCode *int
	lineBuf  bytes.Buffer
}

func newCaptureWriter(w http.ResponseWriter, isNDJSON bool) *captureWriter {
	return &captureWriter{w: w, status: http.StatusOK, isNDJSON: isNDJSON}
}

func (c *captureWriter) Header() http.Header { return c.w.Header() }

func (c *captureWriter) WriteHeader(code int) {
	c.status = code
	c.w.WriteHeader(code)
}

func (c *captureWriter) Flush() {
	if fl, ok := c.w.(http.Flusher); ok {
		fl.Flush()
	}
}

func (c *captureWriter) Write(p []byte) (int, error) {
	n, err := c.w.Write(p)
	if n > 0 {
		if c.isNDJSON {
			c.consumeNDJSON(p[:n])
		} else {
			c.outBytes += int64(n)
		}
	}
	return n, err
}

func (c *captureWriter) consumeNDJSON(chunk []byte) {
	c.lineBuf.Write(chunk)
	var rem []byte
	data := c.lineBuf.Bytes()
	lastNL := bytes.LastIndexByte(data, '\n')
	if lastNL < 0 {
		return
	}
	complete := data[:lastNL+1]
	rem = append(rem, data[lastNL+1:]...)
	sc := bufio.NewScanner(bytes.NewReader(complete))
	sc.Buffer(make([]byte, 0, 64*1024), 4*1024*1024)
	for sc.Scan() {
		c.parseFrame(sc.Bytes())
	}
	c.lineBuf.Reset()
	c.lineBuf.Write(rem)
}

func (c *captureWriter) parseFrame(line []byte) {
	var ev struct {
		Event    string `json:"event"`
		DataB64  string `json:"data_b64"`
		ExitCode *int   `json:"exit_code"`
	}
	if json.Unmarshal(line, &ev) != nil {
		return
	}
	switch ev.Event {
	case "stdout":
		c.outBytes += int64(base64.StdEncoding.DecodedLen(len(ev.DataB64)))
	case "stderr":
		c.errBytes += int64(base64.StdEncoding.DecodedLen(len(ev.DataB64)))
	case "exited":
		if ev.ExitCode != nil {
			code := *ev.ExitCode
			c.exitCode = &code
		}
	}
}

func (c *captureWriter) finalize(ev *Event) {
	ev.HTTPStatus = c.status
	ev.OutBytes = c.outBytes
	ev.ErrBytes = c.errBytes
	if c.exitCode != nil {
		ev.ExitCode = *c.exitCode
		return
	}
	if c.status >= 400 {
		ev.ExitCode = 1
	}
}

func inspectPatchRequest(r *http.Request, ev *Event) {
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
	var spec struct {
		CWD   string `json:"cwd"`
		Patch string `json:"patch"`
	}
	if json.Unmarshal(raw, &spec) != nil {
		return
	}
	ev.CWD = spec.CWD
	var files []string
	for _, line := range strings.Split(spec.Patch, "\n") {
		t := strings.TrimSpace(line)
		for _, prefix := range []string{"*** Add File: ", "*** Update File: ", "*** Delete File: "} {
			if rest, ok := strings.CutPrefix(t, prefix); ok {
				files = append(files, strings.TrimSpace(rest))
			}
		}
	}
	if len(files) > 0 {
		summary := fmt.Sprintf("%d file(s): %s", len(files), strings.Join(files, ", "))
		ev.CmdHead = truncateRunes(RedactText(summary), maxCmdHeadRunes)
	}
}
