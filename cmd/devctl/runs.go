package main

import (
	"bufio"
	"bytes"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"text/tabwriter"
	"time"
)

var errMissingTask = errors.New("task requires '-- <prog> [args...]', '-f <script>', or shell command")

type taskSpec struct {
	Argv           []string          `json:"argv,omitempty"`
	Shell          string            `json:"shell,omitempty"`
	CWD            string            `json:"cwd,omitempty"`
	Env            map[string]string `json:"env,omitempty"`
	StdinB64       string            `json:"stdin_b64,omitempty"`
	TimeoutSec     int               `json:"timeout_sec,omitempty"`
	Label          string            `json:"label,omitempty"`
	MaxOutputBytes *int              `json:"max_output_bytes,omitempty"`
}

func parseStatusArgs(args []string) (bool, error) {
	showRoutes := false
	for _, a := range args {
		if a == "--routes" {
			showRoutes = true
			continue
		}
		return false, fmt.Errorf("unknown option %q", a)
	}
	return showRoutes, nil
}

func printStatusHealthLine(raw []byte, ep string) int {
	var doc struct {
		ServerVersion  string   `json:"server_version"`
		OS             string   `json:"os"`
		Arch           string   `json:"arch"`
		User           string   `json:"user"`
		Hostname       string   `json:"hostname"`
		DefaultCWD     string   `json:"default_cwd"`
		TokenExpiresAt *int64   `json:"token_expires_at"`
		ClientSHA256   string   `json:"client_sha256"`
		IngressURLs    []string `json:"ingress_urls"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		fmt.Fprintf(os.Stderr, "devctl: invalid health json: %v\n", err)
		return 1
	}
	saveRemoteHome(doc.DefaultCWD)
	if len(doc.IngressURLs) > 0 {
		saveAdvertisedIngressCache(doc.IngressURLs, time.Now())
	}
	updated, updErr := selfUpdateFromPool(doc.ClientSHA256)
	if updErr != nil {
		fmt.Fprintf(os.Stderr, "devctl: self-update skipped: %v\n", updErr)
	}
	ttlStr := "static"
	if doc.TokenExpiresAt != nil {
		rem := max(0, *doc.TokenExpiresAt-time.Now().Unix())
		ttlStr = fmt.Sprintf("%ds", rem)
	}
	osField := ""
	if doc.OS != "" {
		osField = " os=" + doc.OS + "/" + doc.Arch
	}
	epSuffix := ""
	if ep != "" {
		epSuffix = " endpoint=" + ep
	}
	updSuffix := ""
	if updated {
		updSuffix = " client_updated=true"
	}
	fmt.Printf("ok=true server_version=%s client_version=%s%s user=%s@%s cwd=%s ttl_remaining=%s%s%s\n",
		doc.ServerVersion, clientVersion, osField, doc.User, doc.Hostname, doc.DefaultCWD, ttlStr, epSuffix, updSuffix)
	return 0
}

func printDaemonRoutesTable() {
	if ensurePoolDaemon() != nil {
		return
	}
	resp, err := newUnixPoolClient(5 * time.Second).Get("http://unix/_daemon/routes")
	if err != nil {
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return
	}
	var snap RoutesResponse
	if json.NewDecoder(resp.Body).Decode(&snap) != nil {
		return
	}
	tw := tabwriter.NewWriter(os.Stdout, 0, 2, 2, ' ', 0)
	fmt.Fprintln(tw, "ACTIVE\tSTATE\tSOURCE\tEWMA_MS\tFAILS\tCOOLDOWN_MS\tURL")
	for _, r := range snap.Routes {
		mark := ""
		if r.Active {
			mark = "*"
		}
		fmt.Fprintf(tw, "%s\t%s\t%s\t%d\t%d\t%d\t%s\n",
			mark, r.State, r.Source, r.EWMAMS, r.ConsecFailures, r.CooldownRemMS, r.URL)
	}
	_ = tw.Flush()
}

func cmdStatus(args []string) int {
	showRoutes, err := parseStatusArgs(args)
	if err != nil {
		recordClientFailure("status", errCatCLIUsage)
		fmt.Fprintf(os.Stderr, "devctl status: %v\n", err)
		return 2
	}
	status, raw, ep, reqErr := poolJSONRequestWithOp(http.MethodGet, "/v1/health?"+clientTargetQuery(), nil, "status")
	exitCode := 0
	if reqErr != nil {
		exitCode = writeCLIError("devctl", reqErr)
	} else if status != http.StatusOK {
		fmt.Fprintf(os.Stderr, "devctl: HTTP %d: %s\n", status, strings.TrimSpace(string(raw)))
		exitCode = 1
	} else {
		exitCode = printStatusHealthLine(raw, ep)
	}
	if showRoutes {
		printDaemonRoutesTable()
	}
	return exitCode
}

func takeOptVal(args []string, idx int, flagName string) (string, int, error) {
	tok := args[idx]
	if eq := strings.IndexByte(tok, '='); eq >= 0 {
		return tok[eq+1:], idx + 1, nil
	}
	if idx+1 >= len(args) {
		return "", idx, fmt.Errorf("%s requires a value", flagName)
	}
	return args[idx+1], idx + 2, nil
}

func applyScriptFileOpt(spec *taskSpec, path string) error {
	if path == "-" {
		setInvocationInputMode("stdin")
		b, err := io.ReadAll(os.Stdin)
		if err != nil {
			return fmt.Errorf("read stdin script: %w", err)
		}
		spec.Shell = string(b)
		return nil
	}
	setInvocationInputMode("file")
	b, err := os.ReadFile(path)
	if err != nil {
		return fmt.Errorf("read script %s: %w", path, err)
	}
	if strings.EqualFold(filepath.Ext(path), ".py") {
		spec.Argv = []string{"python3", "-"}
		spec.StdinB64 = base64.StdEncoding.EncodeToString(b)
		return nil
	}
	spec.Shell = string(b)
	return nil
}

func isKnownTaskOpt(key string, allowShell bool) bool {
	switch key {
	case "-C", "--cwd", "--label", "--stdin", "--timeout", "--env", "--max-output":
		return true
	case "--shell", "-f", "--file":
		return allowShell
	default:
		return false
	}
}

func applyTaskOpt(spec *taskSpec, key, val string, allowShell bool) error {
	switch key {
	case "-C", "--cwd":
		spec.CWD = normalizeRemotePath(val)
	case "--label":
		spec.Label = val
	case "--shell":
		if !allowShell {
			return errors.New("unknown option '--shell'")
		}
		spec.Shell = val
	case "-f", "--file":
		if !allowShell {
			return fmt.Errorf("unknown option %q", key)
		}
		return applyScriptFileOpt(spec, val)
	case "--stdin":
		return loadStdinOpt(spec, val)
	case "--timeout":
		n, err := strconv.Atoi(val)
		if err != nil {
			return fmt.Errorf("invalid --timeout %q", val)
		}
		spec.TimeoutSec = n
	case "--max-output":
		n, err := strconv.Atoi(val)
		if err != nil || n < 0 {
			return fmt.Errorf("invalid --max-output %q", val)
		}
		spec.MaxOutputBytes = &n
	case "--env":
		return applyEnvOpt(spec, val)
	default:
		return fmt.Errorf("unknown option %q", key)
	}
	return nil
}

func loadStdinOpt(spec *taskSpec, val string) error {
	var data []byte
	var err error
	if val == "-" {
		data, err = io.ReadAll(os.Stdin)
	} else {
		data, err = os.ReadFile(val)
	}
	if err != nil {
		return err
	}
	if len(data) > 0 {
		spec.StdinB64 = base64.StdEncoding.EncodeToString(data)
	}
	return nil
}

func applyEnvOpt(spec *taskSpec, val string) error {
	eq := strings.IndexByte(val, '=')
	if eq <= 0 {
		return fmt.Errorf("invalid --env %q, expected KEY=VALUE", val)
	}
	if spec.Env == nil {
		spec.Env = make(map[string]string)
	}
	spec.Env[val[:eq]] = val[eq+1:]
	return nil
}

func consumeTaskOption(spec *taskSpec, args []string, idx int, allowShell bool) (int, error) {
	tok := args[idx]
	if tok == "--no-trunc" {
		zero := 0
		spec.MaxOutputBytes = &zero
		return idx + 1, nil
	}
	key := tok
	if eq := strings.IndexByte(tok, '='); eq >= 0 {
		key = tok[:eq]
	}
	if !isKnownTaskOpt(key, allowShell) {
		return idx, fmt.Errorf("unknown option %q", key)
	}
	val, nextIdx, err := takeOptVal(args, idx, key)
	if err != nil {
		return idx, err
	}
	return nextIdx, applyTaskOpt(spec, key, val, allowShell)
}

func parseTaskArgs(args []string, allowShell, positionalIsShell bool) (taskSpec, error) {
	spec := taskSpec{Env: make(map[string]string)}
	i := 0
	for i < len(args) {
		tok := args[i]
		if tok == "--" {
			assignTrailing(&spec, args[i+1:], false)
			break
		}
		if !strings.HasPrefix(tok, "-") {
			assignTrailing(&spec, args[i:], positionalIsShell)
			break
		}
		nextIdx, err := consumeTaskOption(&spec, args, i, allowShell)
		if err != nil {
			return spec, err
		}
		i = nextIdx
	}
	if len(spec.Argv) == 0 && strings.TrimSpace(spec.Shell) == "" {
		return spec, errMissingTask
	}
	if len(spec.Argv) > 0 && spec.Shell != "" {
		return spec, errors.New("cannot combine argv with shell/-f")
	}
	return spec, nil
}

func joinShellRest(rest []string) string {
	if len(rest) == 1 {
		return rest[0]
	}
	norm := make([]string, len(rest))
	for i, tok := range rest {
		p := normalizeRemotePath(tok)
		if strings.ContainsAny(p, " \t") && !strings.ContainsAny(p, "'\"") {
			p = "'" + p + "'"
		}
		norm[i] = p
	}
	return strings.Join(norm, " ")
}

func assignTrailing(spec *taskSpec, rest []string, asShell bool) {
	if len(rest) == 0 {
		return
	}
	if len(spec.Argv) > 0 {
		spec.Argv = append(spec.Argv, normalizeArgv(rest)...)
		return
	}
	if asShell && !isMetacharFreeArgv(rest) {
		spec.Shell = joinShellRest(rest)
		return
	}
	spec.Argv = normalizeArgv(rest)
}

func isMetacharFreeArgv(rest []string) bool {
	if len(rest) == 0 {
		return false
	}
	if len(rest) == 1 && strings.ContainsAny(rest[0], " \t\r\n'\"") {
		return false
	}
	if isEnvAssignment(rest[0]) {
		return false
	}
	for _, tok := range rest {
		if strings.ContainsAny(tok, "|;><$`~*?\n{}!#\\") || strings.Contains(tok, "&&") {
			return false
		}
	}
	return true
}

func isEnvAssignment(tok string) bool {
	eq := strings.IndexByte(tok, '=')
	if eq <= 0 {
		return false
	}
	for i := 0; i < eq; i++ {
		c := tok[i]
		isLetter := (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || c == '_'
		isDigit := c >= '0' && c <= '9'
		if i == 0 && !isLetter {
			return false
		}
		if !isLetter && !isDigit {
			return false
		}
	}
	return true
}

func normalizeArgv(tokens []string) []string {
	out := make([]string, len(tokens))
	for i, tok := range tokens {
		out[i] = normalizeRemoteArgvToken(tok)
	}
	return out
}

func parseTaskWithStdinFallback(args []string, allowShell, positionalIsShell bool) (taskSpec, error) {
	spec, err := parseTaskArgs(args, allowShell, positionalIsShell)
	if errors.Is(err, errMissingTask) && !stdinIsTTY() {
		raw, rerr := io.ReadAll(os.Stdin)
		if rerr == nil && strings.TrimSpace(string(raw)) != "" {
			spec.Shell = string(raw)
			return spec, nil
		}
	}
	return spec, err
}

func recordRunInvocationModes(spec taskSpec) {
	switch {
	case spec.MaxOutputBytes == nil:
		setInvocationCapMode("default")
	case *spec.MaxOutputBytes == 0:
		setInvocationCapMode("unlimited")
	default:
		setInvocationCapMode("custom")
	}
	if currentInvocationMeta().InputMode != "" {
		return
	}
	if spec.StdinB64 != "" {
		setInvocationInputMode("stdin")
	} else if spec.Shell != "" || len(spec.Argv) > 0 {
		setInvocationInputMode("inline")
	} else {
		setInvocationInputMode("none")
	}
}

func streamRunSpec(spec taskSpec, legacyExec bool) int {
	if err := ensurePoolDaemon(); err != nil {
		fmt.Fprintf(os.Stderr, "devctl: %v\n", err)
		return 255
	}
	rawSpec, err := json.Marshal(spec)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl: %v\n", err)
		return 2
	}
	req, err := http.NewRequest(http.MethodPost, "http://unix/v1/runs", bytes.NewReader(rawSpec))
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl: %v\n", err)
		return 255
	}
	req.Header.Set("Content-Type", "application/json")
	op := "run-shell"
	if len(spec.Argv) > 0 {
		op = "run-argv"
	}
	recordRunInvocationModes(spec)
	applyTelemetryHeaders(req.Header, op, legacyExec)
	claimed := attachPiggybackTelemetry(req.Header)
	client := newUnixPoolClient(0)
	resp, err := client.Do(req)
	if err != nil {
		settleTelemetryBatch(op, nil, claimed)
		fmt.Fprintf(os.Stderr, "devctl: stream error: %v\n", err)
		return 255
	}
	dialMS, recordTiming := settleTelemetryBatch(op, resp, claimed)
	defer func() {
		_ = resp.Body.Close()
		if recordTiming {
			recordCompletedTiming(op, dialMS)
		}
	}()
	if outageErr := checkTotalOutageResp(resp); outageErr != nil {
		_, _ = io.Copy(io.Discard, resp.Body)
		return writeCLIError("devctl", outageErr)
	}
	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(resp.Body)
		fmt.Fprintf(os.Stderr, "devctl: HTTP %d: %s\n", resp.StatusCode, strings.TrimSpace(string(body)))
		if resp.StatusCode == http.StatusBadGateway {
			return 255
		}
		return 1
	}
	return consumeNDJSONFrames(resp.Body)
}

func consumeNDJSONFrames(r io.Reader) int {
	br := bufio.NewReaderSize(r, 64*1024)
	var exitCode *int
	for {
		line, err := br.ReadBytes('\n')
		trimmed := bytes.TrimSpace(line)
		if len(trimmed) > 0 {
			code, fatal := handleRunFrame(trimmed)
			if fatal {
				return 255
			}
			if code != nil {
				exitCode = code
			}
		}
		if err != nil {
			break
		}
	}
	if exitCode == nil {
		fmt.Fprintln(os.Stderr, "devctl: stream ended before exited event")
		return 255
	}
	return *exitCode
}

func handleRunFrame(line []byte) (*int, bool) {
	var ev struct {
		Event    string `json:"event"`
		DataB64  string `json:"data_b64"`
		ExitCode *int   `json:"exit_code"`
		Error    string `json:"error"`
	}
	if json.Unmarshal(line, &ev) != nil {
		return nil, false
	}
	switch ev.Event {
	case "stdout":
		if dec, err := base64.StdEncoding.DecodeString(ev.DataB64); err == nil {
			_, _ = os.Stdout.Write(dec)
		}
	case "stderr":
		if dec, err := base64.StdEncoding.DecodeString(ev.DataB64); err == nil {
			_, _ = os.Stderr.Write(dec)
		}
	case "exited":
		c := 1
		if ev.ExitCode != nil {
			c = *ev.ExitCode
		}
		return &c, false
	case "transport_error":
		fmt.Fprintf(os.Stderr, "devctl: %s\n", ev.Error)
		return nil, true
	}
	return nil, false
}
