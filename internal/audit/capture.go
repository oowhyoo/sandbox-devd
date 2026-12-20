package audit

import (
	"bufio"
	"bytes"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strings"
)

type captureWriter struct {
	w        http.ResponseWriter
	status   int
	isNDJSON bool
	outBytes int64
	errBytes int64
	exitCode *int
	lineBuf  bytes.Buffer
	errBuf   bytes.Buffer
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
		if c.status >= http.StatusBadRequest && c.errBuf.Len() < maxErrCaptureBytes {
			rem := maxErrCaptureBytes - c.errBuf.Len()
			c.errBuf.Write(p[:min(n, rem)])
		}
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
	if c.status >= http.StatusBadRequest {
		ev.Err = extractErrorSummary(c.errBuf.Bytes())
	}
	if c.exitCode != nil {
		ev.ExitCode = *c.exitCode
		return
	}
	if c.status >= 400 {
		ev.ExitCode = 1
	}
}

func extractErrorSummary(raw []byte) string {
	trimmed := strings.TrimSpace(string(raw))
	if trimmed == "" {
		return ""
	}
	msg := parseErrorField(raw)
	if msg == "" {
		msg = trimmed
	}
	msg = strings.Join(strings.Fields(msg), " ")
	return truncateRunes(RedactText(msg), maxErrSummaryRunes)
}

func parseErrorField(raw []byte) string {
	var env struct {
		Error json.RawMessage `json:"error"`
	}
	if json.Unmarshal(raw, &env) != nil || len(env.Error) == 0 {
		return ""
	}
	var s string
	if json.Unmarshal(env.Error, &s) == nil {
		return strings.TrimSpace(s)
	}
	var obj struct {
		Code    string `json:"code"`
		Message string `json:"message"`
	}
	if json.Unmarshal(env.Error, &obj) != nil {
		return ""
	}
	code, msg := strings.TrimSpace(obj.Code), strings.TrimSpace(obj.Message)
	if code != "" && msg != "" {
		return code + ": " + msg
	}
	if code != "" {
		return code
	}
	return msg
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

func inspectWriteRequest(r *http.Request, ev *Event) {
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
		CWD       string `json:"cwd"`
		Path      string `json:"path"`
		Content   string `json:"content"`
		Overwrite bool   `json:"overwrite"`
		Append    bool   `json:"append"`
	}
	if json.Unmarshal(raw, &spec) != nil {
		return
	}
	ev.CWD = spec.CWD
	mode := "create"
	if spec.Append {
		mode = "append"
	} else if spec.Overwrite {
		mode = "overwrite"
	}
	summary := fmt.Sprintf("%s %s (%dB)", mode, spec.Path, len(spec.Content))
	ev.CmdHead = truncateRunes(RedactText(summary), maxCmdHeadRunes)
}

func inspectEditRequest(r *http.Request, ev *Event) {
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
		CWD   string            `json:"cwd"`
		Path  string            `json:"path"`
		Edits []json.RawMessage `json:"edits"`
	}
	if json.Unmarshal(raw, &spec) != nil {
		return
	}
	ev.CWD = spec.CWD
	summary := fmt.Sprintf("%s (%d edit(s))", spec.Path, len(spec.Edits))
	ev.CmdHead = truncateRunes(RedactText(summary), maxCmdHeadRunes)
}
