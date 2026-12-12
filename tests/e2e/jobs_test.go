package e2e_test

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

func TestAsyncJobsLifecycleOffsetsCancelAndRetention(t *testing.T) {
	env := setupRunEnv(t)

	// 1. Start background job via devctl job start --label build-check -- ... (<1s return) & list
	pyStream := `
import sys, time
for i in range(5):
    sys.stdout.write(f"out-line-{i}\n")
    sys.stdout.flush()
    sys.stderr.write(f"err-line-{i}\n")
    sys.stderr.flush()
    time.sleep(0.15)
sys.exit(23)
`
	t0 := time.Now()
	startOut, startErr, code := env.runDevctl(nil, "job", "start", "--label", "build-check", "--", "python3", "-c", pyStream)
	if code != 0 {
		t.Fatalf("devctl job start failed (%d): %s", code, string(startErr))
	}
	if time.Since(t0) > 2*time.Second {
		t.Fatalf("devctl job start took too long: %v", time.Since(t0))
	}
	jobID := strings.TrimSpace(string(startOut))
	if !strings.HasPrefix(jobID, "job_") {
		t.Fatalf("expected job_id starting with job_, got %q", jobID)
	}

	listOut, listErr, code := env.runDevctl(nil, "job", "list")
	if code != 0 || !strings.Contains(string(listOut), jobID) || !strings.Contains(string(listOut), "build-check") {
		t.Fatalf("devctl job list missing job/label: code=%d out=%q err=%q", code, string(listOut), string(listErr))
	}

	// 2. Cursor-based incremental polling reconstructs exact stdout & stderr with small max_bytes
	var accOut, accErr bytes.Buffer
	var outOff, errOff int64
	for {
		u := fmt.Sprintf("%s/v1/jobs/%s?stdout_offset=%d&stderr_offset=%d&max_bytes=12", env.baseURL, jobID, outOff, errOff)
		req, _ := http.NewRequest(http.MethodGet, u, nil)
		req.Header.Set("Authorization", "Bearer "+env.token)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("GET job: %v", err)
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("GET job status=%d body=%s", resp.StatusCode, string(body))
		}
		var doc struct {
			State            string `json:"state"`
			ExitCode         *int   `json:"exit_code"`
			StdoutB64        string `json:"stdout_b64"`
			NextStdoutOffset int64  `json:"next_stdout_offset"`
			StderrB64        string `json:"stderr_b64"`
			NextStderrOffset int64  `json:"next_stderr_offset"`
		}
		_ = json.Unmarshal(body, &doc)
		if doc.StdoutB64 != "" {
			chunk, _ := base64.StdEncoding.DecodeString(doc.StdoutB64)
			accOut.Write(chunk)
		}
		if doc.StderrB64 != "" {
			chunk, _ := base64.StdEncoding.DecodeString(doc.StderrB64)
			accErr.Write(chunk)
		}
		outOff = doc.NextStdoutOffset
		errOff = doc.NextStderrOffset
		if doc.State != "running" && doc.StdoutB64 == "" && doc.StderrB64 == "" {
			if doc.ExitCode == nil || *doc.ExitCode != 23 {
				t.Fatalf("expected exit_code 23, got %v (state=%s)", doc.ExitCode, doc.State)
			}
			break
		}
		time.Sleep(40 * time.Millisecond)
	}

	var wantOut, wantErr strings.Builder
	for i := 0; i < 5; i++ {
		fmt.Fprintf(&wantOut, "out-line-%d\n", i)
		fmt.Fprintf(&wantErr, "err-line-%d\n", i)
	}
	if accOut.String() != wantOut.String() || accErr.String() != wantErr.String() {
		t.Fatalf("cursor log mismatch:\nout=%q (want %q)\nerr=%q (want %q)", accOut.String(), wantOut.String(), accErr.String(), wantErr.String())
	}

	// 3. devctl job logs --follow propagates remote exit code 23 and full logs
	fOut, fErr, fCode := env.runDevctl(nil, "job", "logs", jobID, "--follow")
	if fCode != 23 || string(fOut) != wantOut.String() || string(fErr) != wantErr.String() {
		t.Fatalf("job logs --follow mismatch: code=%d out=%q err=%q", fCode, string(fOut), string(fErr))
	}

	// 3b. devctl job start --wait streams logs in 1 turn and returns job exit code
	wOut, wErr, wCode := env.runDevctl([]byte("printf 'wait-out\n'; printf 'wait-err\n' >&2; exit 17\n"), "-w", "--label", "waited-job")
	if wCode != 17 || string(wOut) != "wait-out\n" || string(wErr) != "wait-err\n" {
		t.Fatalf("job start -w mismatch: code=%d out=%q err=%q", wCode, string(wOut), string(wErr))
	}
	wList, _, _ := env.runDevctl(nil, "job", "list")
	if !strings.Contains(string(wList), "label=waited-job") {
		t.Fatalf("expected waited-job in job list, got %q", string(wList))
	}

	// 4. Cancel running job with grandchild & idempotent second cancel
	pidFile := filepath.Join(env.homeDir, "job-gc.pid")
	spawnShell := "python3 -c 'import subprocess,time; p=subprocess.Popen([\"sleep\",\"60\"]); open(\"" + pidFile + "\",\"w\").write(str(p.pid)); time.sleep(60)'"
	cStartOut, cStartErr, code := env.runDevctl(nil, "job", "start", "--shell", spawnShell)
	if code != 0 {
		t.Fatalf("start cancelable job failed: %s", string(cStartErr))
	}
	cancelJobID := strings.TrimSpace(string(cStartOut))

	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if _, err := os.Stat(pidFile); err == nil {
			break
		}
		time.Sleep(40 * time.Millisecond)
	}
	gcRaw, err := os.ReadFile(pidFile)
	if err != nil {
		t.Fatalf("grandchild pid file never written: %v", err)
	}
	gcPID, _ := strconv.Atoi(strings.TrimSpace(string(gcRaw)))

	for attempt := 0; attempt < 2; attempt++ {
		_, cErr, cCode := env.runDevctl(nil, "job", "cancel", cancelJobID)
		if cCode != 0 {
			t.Fatalf("cancel attempt %d failed (%d): %s", attempt, cCode, string(cErr))
		}
	}
	if !isProcessTerminated(gcPID) {
		t.Fatalf("grandchild pid %d still running after job cancel", gcPID)
	}

	// 5. Retention cap (50 finished jobs) cleans oldest finished while keeping running job alive
	keeperOut, _, code := env.runDevctl(nil, "job", "start", "--", "sleep", "30")
	if code != 0 {
		t.Fatalf("start keeper job failed")
	}
	keeperID := strings.TrimSpace(string(keeperOut))
	t.Cleanup(func() {
		_, _, _ = env.runDevctl(nil, "job", "cancel", keeperID)
	})

	for i := 0; i < 52; i++ {
		rawReq, _ := json.Marshal(map[string]any{"argv": []string{"true"}})
		req, _ := http.NewRequest(http.MethodPost, env.baseURL+"/v1/jobs", bytes.NewReader(rawReq))
		req.Header.Set("Authorization", "Bearer "+env.token)
		req.Header.Set("Content-Type", "application/json")
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatalf("create job %d: %v", i, err)
		}
		resp.Body.Close()
		time.Sleep(15 * time.Millisecond)
	}
	time.Sleep(300 * time.Millisecond)

	// Trigger one more completed job to ensure GC sweeps completed count <= 50
	_, _, _ = env.runDevctl(nil, "job", "start", "--", "true")
	time.Sleep(200 * time.Millisecond)

	// Oldest finished job (jobID) must have been evicted, while keeperID (running) still exists
	oldReq, _ := http.NewRequest(http.MethodGet, env.baseURL+"/v1/jobs/"+jobID, nil)
	oldReq.Header.Set("Authorization", "Bearer "+env.token)
	oldResp, _ := http.DefaultClient.Do(oldReq)
	oldResp.Body.Close()
	if oldResp.StatusCode != http.StatusNotFound {
		t.Fatalf("expected oldest completed job %s to be evicted (404), got %d", jobID, oldResp.StatusCode)
	}

	keepReq, _ := http.NewRequest(http.MethodGet, env.baseURL+"/v1/jobs/"+keeperID, nil)
	keepReq.Header.Set("Authorization", "Bearer "+env.token)
	keepResp, _ := http.DefaultClient.Do(keepReq)
	keepResp.Body.Close()
	if keepResp.StatusCode != http.StatusOK {
		t.Fatalf("expected running keeper job %s to remain intact, got %d", keeperID, keepResp.StatusCode)
	}
}

func TestAsyncJobsPersistAndRecoverAcrossDevdRestart(t *testing.T) {
	devctlBin := setupRunEnv(t).devctl
	bin, metaDir, homeDir := buildDevdBinary(t), t.TempDir(), t.TempDir()
	t.Setenv("HOME", homeDir)
	cfgPath, clientCfg := filepath.Join(metaDir, "config.json"), filepath.Join(metaDir, "client.json")
	if out, err := exec.Command(bin, "init", "--config", cfgPath).CombinedOutput(); err != nil {
		t.Fatalf("init: %v\n%s", err, string(out))
	}
	tok, _ := issueToken(t, bin, cfgPath, "1h")
	srvCmd := exec.Command(bin, "serve", "--config", cfgPath, "--listen", "127.0.0.1:0")
	outPipe, _ := srvCmd.StdoutPipe()
	if err := srvCmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = srvCmd.Process.Kill(); _ = srvCmd.Wait() })
	var buf [256]byte
	n, _ := outPipe.Read(buf[:])
	setURL := func(u string) {
		b, _ := json.Marshal(map[string]string{"base_url": u + "/devd", "token": tok})
		_ = os.WriteFile(clientCfg, b, 0o600)
	}
	setURL("http://" + strings.TrimSpace(strings.TrimPrefix(strings.Split(string(buf[:n]), "\n")[0], "LISTENING ")))
	env := &runEnv{t: t, homeDir: homeDir, token: tok, devctl: devctlBin, clientEnv: append(os.Environ(), "DEVCTL_CONFIG="+clientCfg, "DEVCTL_STATE_DIR="+filepath.Join(metaDir, "state"))}
	t.Cleanup(func() { _, _, _ = env.runDevctl(nil, "pool-stop") })
	mustCtl := func(args ...string) string {
		out, errOut, code := env.runDevctl(nil, args...)
		if code != 0 {
			t.Fatalf("devctl %v (%d): %s", args, code, string(errOut))
		}
		return string(out)
	}
	doneID := strings.TrimSpace(mustCtl("job", "start", "--shell", "printf 'saved-out\n'; printf 'saved-err\n' >&2"))
	if fOut, fErr, fCode := env.runDevctl(nil, "job", "logs", doneID, "--follow"); fCode != 0 || string(fOut) != "saved-out\n" || string(fErr) != "saved-err\n" {
		t.Fatalf("initial logs: code=%d out=%q err=%q", fCode, string(fOut), string(fErr))
	}
	pidFile := filepath.Join(homeDir, "restart-gc.pid")
	runID := strings.TrimSpace(mustCtl("job", "start", "--shell", "python3 -c 'import subprocess,time; p=subprocess.Popen([\"sleep\",\"60\"]); open(\""+pidFile+"\",\"w\").write(str(p.pid)); time.sleep(60)'"))
	for dl := time.Now().Add(3 * time.Second); time.Now().Before(dl); time.Sleep(40 * time.Millisecond) {
		if _, err := os.Stat(pidFile); err == nil {
			break
		}
	}
	gcRaw, _ := os.ReadFile(pidFile)
	gcPID, _ := strconv.Atoi(strings.TrimSpace(string(gcRaw)))
	_ = srvCmd.Process.Kill()
	_ = srvCmd.Wait()
	if isProcessTerminated(gcPID) {
		t.Fatalf("detached grandchild (%d) died with devd", gcPID)
	}
	deadID := "job_20260101_dead99"
	deadDir := filepath.Join(homeDir, ".cache", "devd", "jobs", deadID)
	_ = os.MkdirAll(deadDir, 0o700)
	_ = os.WriteFile(filepath.Join(deadDir, "meta.json"), []byte(fmt.Sprintf(`{"job_id":%q,"state":"running","pid":99999999,"proc_start_ticks":77,"created_at_ms":%d}`, deadID, time.Now().UnixMilli()-9000)), 0o600)
	_, _, _ = env.runDevctl(nil, "pool-stop")
	baseURL2 := startDevdServer(t, bin, cfgPath)
	setURL(baseURL2)
	jReq, _ := http.NewRequest(http.MethodGet, baseURL2+"/v1/jobs", nil)
	jReq.Header.Set("Authorization", "Bearer "+tok)
	jResp, err := http.DefaultClient.Do(jReq)
	if err != nil {
		t.Fatal(err)
	}
	var listDoc struct {
		Jobs []struct {
			JobID string `json:"job_id"`
			State string `json:"state"`
			PID   int    `json:"pid"`
		} `json:"jobs"`
	}
	_ = json.NewDecoder(jResp.Body).Decode(&listDoc)
	jResp.Body.Close()
	states, pids := map[string]string{}, map[string]int{}
	for _, j := range listDoc.Jobs {
		states[j.JobID], pids[j.JobID] = j.State, j.PID
	}
	t.Cleanup(func() {
		forceKillGroup(pids[runID])
	})
	if states[doneID] != "succeeded" || states[runID] != "running" || states[deadID] != "interrupted" {
		t.Fatalf("GET /v1/jobs states=%v", states)
	}
	if lOut := mustCtl("job", "list"); !strings.Contains(lOut, doneID+"\tstate=succeeded") || !strings.Contains(lOut, runID+"\tstate=running") || !strings.Contains(lOut, deadID+"\tstate=interrupted") {
		t.Fatalf("job list mismatch: %q", lOut)
	}
	if logOut, logErr, logCode := env.runDevctl(nil, "job", "logs", doneID); logCode != 0 || string(logOut) != "saved-out\n" || string(logErr) != "saved-err\n" {
		t.Fatalf("reloaded logs: code=%d out=%q err=%q", logCode, string(logOut), string(logErr))
	}
	if cOut := mustCtl("job", "cancel", runID); !strings.Contains(cOut, "state=canceled") {
		t.Fatalf("cancel recovered job: %q", cOut)
	}
	if !isProcessTerminated(pids[runID]) || !isProcessTerminated(gcPID) {
		t.Fatalf("expected recovered job (%d) and grandchild (%d) terminated", pids[runID], gcPID)
	}
}

func TestJobStartPositionalCommandAndLegacyForms(t *testing.T) {
	env := setupRunEnv(t)

	// 1. Positional shell command with -w
	out, errOut, code := env.runDevctl(nil, "job", "start", "-w", "--label", "pos-wait", `printf 'pos-wait-ok\n'`)
	if code != 0 || string(out) != "pos-wait-ok\n" {
		t.Fatalf("positional -w failed: code=%d out=%q err=%q", code, string(out), string(errOut))
	}

	// 2. Positional shell command detached (returns job_id)
	bgIDOut, bgErr, code := env.runDevctl(nil, "job", "start", "--label", "pos-bg", `printf 'pos-bg-ok\n'`)
	if code != 0 || !strings.HasPrefix(strings.TrimSpace(string(bgIDOut)), "job_") {
		t.Fatalf("positional detached failed: code=%d out=%q err=%q", code, string(bgIDOut), string(bgErr))
	}
	logOut, logErr, code := env.runDevctl(nil, "job", "logs", strings.TrimSpace(string(bgIDOut)), "--follow")
	if code != 0 || string(logOut) != "pos-bg-ok\n" {
		t.Fatalf("positional detached logs failed: code=%d out=%q err=%q", code, string(logOut), string(logErr))
	}

	// 3. Preserved forms: -- <prog> [args...], --shell, -f, and stdin heredoc
	scriptFile := filepath.Join(t.TempDir(), "job-script.sh")
	_ = os.WriteFile(scriptFile, []byte("printf 'file-ok\\n'\n"), 0o600)

	cases := []struct {
		name  string
		stdin []byte
		args  []string
		want  string
	}{
		{"argv", nil, []string{"job", "start", "-w", "--", "python3", "-c", `print("argv-ok")`}, "argv-ok\n"},
		{"shell", nil, []string{"job", "start", "-w", "--shell", `printf 'shell-ok\n'`}, "shell-ok\n"},
		{"file", nil, []string{"job", "start", "-w", "-f", scriptFile}, "file-ok\n"},
		{"stdin", []byte("printf 'stdin-ok\\n'\n"), []string{"job", "start", "-w"}, "stdin-ok\n"},
	}
	for _, tc := range cases {
		o, e, c := env.runDevctl(tc.stdin, tc.args...)
		if c != 0 || string(o) != tc.want {
			t.Fatalf("%s form failed: code=%d out=%q want=%q err=%q", tc.name, c, string(o), tc.want, string(e))
		}
	}
}

func TestJobWaitTailAndFollowTimeout(t *testing.T) {
	env := setupRunEnv(t)

	// 1. Invalid flags rejected locally with exit 2 before any network call
	for _, badArgs := range [][]string{
		{"job", "wait", "job_dummy", "--timeout", "0"},
		{"job", "wait", "job_dummy", "--timeout", "-3"},
		{"job", "wait", "job_dummy", "--tail", "-1"},
		{"job", "logs", "job_dummy", "-f", "--timeout", "0"},
		{"job", "logs", "job_dummy", "--timeout=-5"},
	} {
		_, _, code := env.runDevctl(nil, badArgs...)
		if code != 2 {
			t.Fatalf("expected exit 2 for %v, got %d", badArgs, code)
		}
	}

	// 2. job wait --timeout 30 --tail 20 on 50-line job prints <= 20 lines and returns job exit code
	idOut, errOut, code := env.runDevctl(nil, "job", "start", "--label", "tail-50",
		`for i in $(seq 1 50); do echo "line-$i"; done; exit 7`)
	if code != 0 {
		t.Fatalf("job start tail-50 failed: code=%d err=%q", code, string(errOut))
	}
	jobID := strings.TrimSpace(string(idOut))
	wOut, wErr, wCode := env.runDevctl(nil, "job", "wait", jobID, "--timeout", "30", "--tail", "20")
	if wCode != 7 {
		t.Fatalf("expected job wait exit 7, got %d (out=%q err=%q)", wCode, string(wOut), string(wErr))
	}
	lines := strings.Split(strings.TrimSpace(string(wOut)), "\n")
	if len(lines) != 20 || lines[0] != "line-31" || lines[19] != "line-50" {
		t.Fatalf("expected last 20 lines (line-31..line-50), got %d lines: %v", len(lines), lines)
	}

	// 3. Long-running job: job wait --timeout 2 --tail 10 and job logs -f --timeout 2 exit 124 while job stays running
	longIDOut, longErr, code := env.runDevctl(nil, "job", "start", "--label", "long-sleep",
		`echo "started-ok"; sleep 20`)
	if code != 0 {
		t.Fatalf("job start long-sleep failed: code=%d err=%q", code, string(longErr))
	}
	longID := strings.TrimSpace(string(longIDOut))
	t.Cleanup(func() { _, _, _ = env.runDevctl(nil, "job", "cancel", longID) })

	wtOut, wtErr, wtCode := env.runDevctl(nil, "job", "wait", longID, "--timeout", "2", "--tail", "10")
	if wtCode != 124 || !strings.Contains(string(wtOut), "started-ok") || !strings.Contains(string(wtErr), "timeout after 2s") {
		t.Fatalf("unexpected job wait timeout: code=%d out=%q err=%q", wtCode, string(wtOut), string(wtErr))
	}

	ltOut, ltErr, ltCode := env.runDevctl(nil, "job", "logs", longID, "-f", "--timeout", "2")
	if ltCode != 124 || !strings.Contains(string(ltOut), "started-ok") || !strings.Contains(string(ltErr), "timeout after 2s") {
		t.Fatalf("unexpected job logs timeout: code=%d out=%q err=%q", ltCode, string(ltOut), string(ltErr))
	}

	listOut, _, listCode := env.runDevctl(nil, "job", "list")
	if listCode != 0 || !strings.Contains(string(listOut), longID+"\tstate=running") {
		t.Fatalf("expected %s to remain running, got list=%q", longID, string(listOut))
	}
}
