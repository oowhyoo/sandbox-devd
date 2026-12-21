package e2e_test

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"

	"devd/internal/audit"
)

func TestFullStackObservabilityAuditReport(t *testing.T) {
	bin := buildDevdBinary(t)
	env := setupRunEnv(t)
	auditPath := filepath.Join(env.homeDir, ".local", "share", "devd", "audit.jsonl")
	cacheDir := t.TempDir()
	workDir := t.TempDir()

	runClient := func(args ...string) (string, string, int) {
		cmd := exec.Command(env.devctl, args...)
		cmd.Dir = workDir
		cmd.Env = append(append([]string{}, env.clientEnv...), "XDG_CACHE_HOME="+cacheDir)
		var outBuf, errBuf bytes.Buffer
		cmd.Stdout = &outBuf
		cmd.Stderr = &errBuf
		err := cmd.Run()
		code := 0
		if err != nil {
			if ee, ok := err.(*exec.ExitError); ok {
				code = ee.ExitCode()
			} else {
				code = -1
			}
		}
		return outBuf.String(), errBuf.String(), code
	}

	// 1. Pre-response local failures: retired command + CLI typo (exit code 2 preserved)
	_, errOut, code := runClient("patch", "foo.go")
	if code != 2 || !strings.Contains(errOut, `unknown subcommand "patch"`) {
		t.Fatalf("retired patch unexpected: code=%d stderr=%q", code, errOut)
	}
	_, errOut, code = runClient("stat")
	if code != 2 || !strings.Contains(errOut, `unknown subcommand "stat"`) {
		t.Fatalf("typo stat unexpected: code=%d stderr=%q", code, errOut)
	}

	// 2. First authenticated call flushes both client_failure items and buffers its own timing
	stOut, stErr, code := runClient("status")
	if code != 0 || !strings.HasPrefix(stOut, "ok=true ") {
		t.Fatalf("status failed: code=%d out=%q err=%q", code, stOut, stErr)
	}

	// 3. Spilled run command followed by 2 read_file calls on the spill file
	bigCmd := `python3 -c "print('LINE_' + 'x'*80 + '\n', end=''); [print(f'row {i:04d} ' + 'a'*60) for i in range(500)]"`
	runOut, runErr, code := runClient(bigCmd)
	if code != 0 {
		t.Fatalf("spilled run failed: code=%d out=%q err=%q", code, runOut, runErr)
	}
	reSpill := regexp.MustCompile(`(/[^\s'\"]+spill[^\s'\"]+)`)
	m := reSpill.FindStringSubmatch(runOut)
	if len(m) < 2 {
		t.Fatalf("expected spill file path in output:\n%s", runOut)
	}
	spillFile := m[1]
	if _, e, c := runClient("read_file", spillFile, "--start-line", "1", "--end-line", "20"); c != 0 {
		t.Fatalf("read_file spill page 1 failed: code=%d err=%q", c, e)
	}
	if _, e, c := runClient("read_file", spillFile, "--start-line", "21", "--end-line", "40"); c != 0 {
		t.Fatalf("read_file spill page 2 failed: code=%d err=%q", c, e)
	}

	// 4. edit_file Tier 1 success + match error
	targetFile := filepath.Join(env.homeDir, "sample.txt")
	if err := os.WriteFile(targetFile, []byte("hello world\n"), 0o644); err != nil {
		t.Fatalf("write targetFile: %v", err)
	}
	if _, e, c := runClient("edit_file", targetFile, "--target", "hello world", "--replacement", "hi world"); c != 0 {
		t.Fatalf("edit_file success failed: code=%d err=%q", c, e)
	}
	if _, _, c := runClient("edit_file", targetFile, "--target", "does-not-exist", "--replacement", "nope"); c == 0 {
		t.Fatalf("expected edit_file miss to fail")
	}

	// 5. One more status call so the prior edit_file timing is flushed
	if _, e, c := runClient("status"); c != 0 {
		t.Fatalf("final status failed: code=%d err=%q", c, e)
	}

	// 6. Unauthorized request carrying spoofed X-Devctl-Telemetry must return 401 and NOT persist telemetry
	spoofJSON := `{"v":1,"items":[{"id":"spoof12345678","k":"failure","op":"patch","err_cat":"retired_cmd","client_dur_ms":1,"at_ms":` + jsonNumber(time.Now().UnixMilli()) + `}]}`
	req, _ := http.NewRequest(http.MethodGet, env.baseURL+"/v1/health", nil)
	req.Header.Set("Authorization", "Bearer invalid-token")
	req.Header.Set("X-Devctl-Telemetry", base64.RawURLEncoding.EncodeToString([]byte(spoofJSON)))
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("unauth health request failed: %v", err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 for invalid token, got %d", resp.StatusCode)
	}

	// 7. Count server-only events and append a historical pre-v2 row for backward-compat verification
	histLine := `{"ts":"` + time.Now().UTC().Format(time.RFC3339Nano) + `","sid":"hist0001","seq":1,"cver":"0.1.0","sver":"0.1.0","op":"status","http_status":200,"exit_code":0,"dur_ms":12}` + "\n"
	f, err := os.OpenFile(auditPath, os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		t.Fatalf("open audit log: %v", err)
	}
	if _, err := f.WriteString(histLine); err != nil {
		_ = f.Close()
		t.Fatalf("append historical row: %v", err)
	}
	_ = f.Close()

	// Run devd audit --json
	jsonOut, err := exec.Command(bin, "audit", "--log", auditPath, "--json").CombinedOutput()
	if err != nil {
		t.Fatalf("devd audit --json failed: %v\n%s", err, string(jsonOut))
	}
	var rep audit.Report
	if err := json.Unmarshal(jsonOut, &rep); err != nil {
		t.Fatalf("unmarshal audit report: %v\n%s", err, string(jsonOut))
	}
	if rep.SkippedLines != 0 {
		t.Fatalf("expected 0 skipped lines on mixed historical+v2 log, got %d", rep.SkippedLines)
	}
	obs := rep.Observability
	if obs.E2ELatency.Samples == 0 {
		t.Fatalf("expected e2e_latency samples > 0, got %+v", obs.E2ELatency)
	}
	if obs.UnreachableFailures.Total != 2 ||
		obs.UnreachableFailures.ErrCounts["retired_cmd"] != 1 ||
		obs.UnreachableFailures.ErrCounts["cli_typo"] != 1 {
		t.Fatalf("expected 2 unreachable failures (retired_cmd=1, cli_typo=1; spoof rejected), got %+v", obs.UnreachableFailures)
	}
	if obs.SpillReadback.UniqueSpilledRuns != 1 || obs.SpillReadback.UniqueSpilledReadBack != 1 || obs.SpillReadback.SpillReadbackCalls != 2 {
		t.Fatalf("unexpected spill_readback: %+v", obs.SpillReadback)
	}
	if obs.EditQuality.N < 2 || obs.EditQuality.TierCounts["1"] < 1 || obs.EditQuality.FileErrCounts["match"] < 1 {
		t.Fatalf("unexpected edit_quality: %+v", obs.EditQuality)
	}
	if obs.AuthDenied != 1 {
		t.Fatalf("expected auth_denied=1, got %d", obs.AuthDenied)
	}

	// Verify server TotalEvents strictly excludes client_timing, client_failure, and auth_denied
	rawLines, _ := os.ReadFile(auditPath)
	serverCount := 0
	for _, line := range strings.Split(strings.TrimSpace(string(rawLines)), "\n") {
		if line == "" {
			continue
		}
		var ev audit.Event
		if json.Unmarshal([]byte(line), &ev) == nil && ev.RecordKind == "" {
			serverCount++
		}
	}
	if rep.TotalEvents != serverCount {
		t.Fatalf("TotalEvents=%d, want server-only count %d", rep.TotalEvents, serverCount)
	}

	// Verify text output contains all 4 [observability] metrics + auth_denied
	txtOut, err := exec.Command(bin, "audit", "--log", auditPath).CombinedOutput()
	if err != nil {
		t.Fatalf("devd audit text failed: %v\n%s", err, string(txtOut))
	}
	txt := string(txtOut)
	for _, want := range []string{
		"[observability]",
		"e2e_latency:",
		"unreachable_failures (sampled lower bound)=2",
		"spill_readback=100% (1/1, n=1) calls=2",
		"edit_quality=",
		"auth_denied=1",
	} {
		if !strings.Contains(txt, want) {
			t.Fatalf("missing %q in devd audit text output:\n%s", want, txt)
		}
	}
}

func jsonNumber(v int64) string {
	b, _ := json.Marshal(v)
	return string(b)
}
