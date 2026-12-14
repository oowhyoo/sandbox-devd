package main

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"
)

func cmdJob(args []string) int {
	if len(args) == 0 {
		fmt.Fprintln(os.Stderr, "devctl job: usage: devctl job <start|list|logs|wait|cancel>")
		return 2
	}
	switch args[0] {
	case "start":
		return jobStart(args[1:])
	case "list":
		return jobList()
	case "logs":
		return jobLogs(args[1:])
	case "wait":
		return jobWait(args[1:])
	case "cancel":
		return jobCancel(args[1:])
	default:
		fmt.Fprintf(os.Stderr, "devctl job: unknown subcommand %q\n", args[0])
		return 2
	}
}

func extractJobStartWait(args []string) ([]string, bool) {
	wait := false
	rest := make([]string, 0, len(args))
	for i, a := range args {
		if a == "--" {
			rest = append(rest, args[i:]...)
			break
		}
		if a == "--wait" || a == "-w" {
			wait = true
			continue
		}
		rest = append(rest, a)
	}
	return rest, wait
}

func jobStart(args []string) int {
	cleanArgs, wait := extractJobStartWait(args)
	spec, err := parseTaskWithStdinFallback(cleanArgs, true, true)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl job start: %v\n", err)
		return 1
	}
	return startJobFromSpec(spec, wait)
}

func startJobFromSpec(spec taskSpec, wait bool) int {
	status, raw, _, err := poolJSONRequestWithOp(http.MethodPost, "/v1/jobs", spec, "job-start")
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl job start: %v\n", err)
		return 1
	}
	var doc struct {
		JobID string `json:"job_id"`
	}
	if status != http.StatusCreated || json.Unmarshal(raw, &doc) != nil || doc.JobID == "" {
		fmt.Fprintf(os.Stderr, "devctl job start: HTTP %d: %s\n", status, string(raw))
		return 1
	}
	if wait {
		return streamJobLogs(doc.JobID, true, 0, "devctl job start")
	}
	fmt.Println(doc.JobID)
	return 0
}

func jobList() int {
	status, raw, _, err := poolJSONRequestWithOp(http.MethodGet, "/v1/jobs", nil, "job-list")
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl job list: %v\n", err)
		return 1
	}
	var doc struct {
		Jobs []struct {
			JobID    string `json:"job_id"`
			State    string `json:"state"`
			PID      int    `json:"pid"`
			ExitCode *int   `json:"exit_code"`
			Label    string `json:"label"`
		} `json:"jobs"`
	}
	if status != http.StatusOK || json.Unmarshal(raw, &doc) != nil {
		fmt.Fprintf(os.Stderr, "devctl job list: HTTP %d: %s\n", status, string(raw))
		return 1
	}
	for _, j := range doc.Jobs {
		exitStr := "None"
		if j.ExitCode != nil {
			exitStr = fmt.Sprintf("%d", *j.ExitCode)
		}
		fmt.Printf("%s\tstate=%s\tpid=%d\texit=%s\tlabel=%s\n",
			j.JobID, j.State, j.PID, exitStr, j.Label)
	}
	return 0
}

func parseIntFlagValue(args []string, i int, name string) (int, int, error) {
	a := args[i]
	raw := ""
	next := i
	if strings.HasPrefix(a, name+"=") {
		raw = strings.TrimPrefix(a, name+"=")
	} else {
		if i+1 >= len(args) {
			return 0, i, fmt.Errorf("missing value for %s", name)
		}
		next = i + 1
		raw = args[next]
	}
	v, err := strconv.Atoi(raw)
	if err != nil {
		return 0, next, fmt.Errorf("invalid integer for %s: %q", name, raw)
	}
	return v, next, nil
}

func parseJobLogsArgs(args []string) (string, bool, int, error) {
	follow := false
	timeoutSec := 0
	var pos []string
	for i := 0; i < len(args); i++ {
		a := args[i]
		if a == "--follow" || a == "-f" {
			follow = true
			continue
		}
		if a == "--timeout" || strings.HasPrefix(a, "--timeout=") {
			v, next, err := parseIntFlagValue(args, i, "--timeout")
			if err != nil || v <= 0 {
				return "", false, 0, fmt.Errorf("--timeout must be a positive integer")
			}
			timeoutSec = v
			follow = true
			i = next
			continue
		}
		pos = append(pos, a)
	}
	if len(pos) != 1 {
		return "", false, 0, fmt.Errorf("usage: devctl job logs <job_id> [--follow|-f] [--timeout <sec>]")
	}
	return pos[0], follow, timeoutSec, nil
}

func isFlagArg(arg, name string) bool {
	return arg == name || strings.HasPrefix(arg, name+"=")
}

func parsePositiveFlag(args []string, i int, name string, minVal int) (int, int, error) {
	v, next, err := parseIntFlagValue(args, i, name)
	if err != nil || v < minVal {
		return 0, next, fmt.Errorf("%s must be >= %d", name, minVal)
	}
	return v, next, nil
}

func parseJobWaitArgs(args []string) (string, int, int, error) {
	timeoutSec := 0
	tailLines := 50
	var pos []string
	for i := 0; i < len(args); i++ {
		switch {
		case isFlagArg(args[i], "--timeout"):
			v, next, err := parsePositiveFlag(args, i, "--timeout", 1)
			if err != nil {
				return "", 0, 0, err
			}
			timeoutSec, i = v, next
		case isFlagArg(args[i], "--tail"):
			v, next, err := parsePositiveFlag(args, i, "--tail", 0)
			if err != nil {
				return "", 0, 0, err
			}
			tailLines, i = v, next
		default:
			pos = append(pos, args[i])
		}
	}
	if len(pos) != 1 {
		return "", 0, 0, fmt.Errorf("usage: devctl job wait <job_id> [--timeout <sec>] [--tail <lines>]")
	}
	return pos[0], timeoutSec, tailLines, nil
}

type jobLogSnapshot struct {
	State            string `json:"state"`
	ExitCode         *int   `json:"exit_code"`
	StdoutB64        string `json:"stdout_b64"`
	StderrB64        string `json:"stderr_b64"`
	NextStdoutOffset int64  `json:"next_stdout_offset"`
	NextStderrOffset int64  `json:"next_stderr_offset"`
}

func fetchJobLogSnapshot(jobID string, outOff, errOff int64, op string) (jobLogSnapshot, error) {
	var snap jobLogSnapshot
	path := fmt.Sprintf("/v1/jobs/%s?stdout_offset=%d&stderr_offset=%d", jobID, outOff, errOff)
	status, raw, _, err := poolJSONRequestWithOp(http.MethodGet, path, nil, op)
	if err != nil {
		return snap, err
	}
	if status != http.StatusOK || json.Unmarshal(raw, &snap) != nil {
		return snap, fmt.Errorf("HTTP %d: %s", status, string(raw))
	}
	return snap, nil
}

func jobLogs(args []string) int {
	jobID, follow, timeoutSec, err := parseJobLogsArgs(args)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl job logs: %v\n", err)
		return 2
	}
	return streamJobLogs(jobID, follow, timeoutSec, "devctl job logs")
}

func jobWait(args []string) int {
	jobID, timeoutSec, tailLines, err := parseJobWaitArgs(args)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl job wait: %v\n", err)
		return 2
	}
	return waitJobWithTail(jobID, timeoutSec, tailLines)
}

func makeDeadline(timeoutSec int) time.Time {
	if timeoutSec <= 0 {
		return time.Time{}
	}
	return time.Now().Add(time.Duration(timeoutSec) * time.Second)
}

func jobPollOp(base string, isPoll bool) string {
	if isPoll {
		return base + "-poll"
	}
	return base
}

func streamJobLogs(jobID string, follow bool, timeoutSec int, errPrefix string) int {
	var outOff, errOff int64
	deadline := makeDeadline(timeoutSec)
	poll := false
	for {
		op := jobPollOp("job-logs", poll)
		poll = true
		snap, err := fetchJobLogSnapshot(jobID, outOff, errOff, op)
		if err != nil {
			fmt.Fprintf(os.Stderr, "%s (%s): %v\n", errPrefix, jobID, err)
			return 1
		}
		hasMore := writeJobChunks(snap.StdoutB64, snap.StderrB64)
		outOff = snap.NextStdoutOffset
		errOff = snap.NextStderrOffset
		if done, code := checkLogsTerminal(snap, follow, hasMore); done {
			return code
		}
		if !deadline.IsZero() && !time.Now().Before(deadline) {
			fmt.Fprintf(os.Stderr, "%s: timeout after %ds (job_id=%s state=%s); job continues in background\n",
				errPrefix, timeoutSec, jobID, snap.State)
			return 124
		}
		if !hasMore {
			time.Sleep(150 * time.Millisecond)
		}
	}
}

func waitJobWithTail(jobID string, timeoutSec, tailLines int) int {
	var outOff, errOff int64
	var outBuf, errBuf []byte
	deadline := makeDeadline(timeoutSec)
	poll := false
	for {
		op := jobPollOp("job-wait", poll)
		poll = true
		snap, err := fetchJobLogSnapshot(jobID, outOff, errOff, op)
		if err != nil {
			fmt.Fprintf(os.Stderr, "devctl job wait (%s): %v\n", jobID, err)
			return 1
		}
		hasMore := false
		if b := decodeB64(snap.StdoutB64); len(b) > 0 {
			outBuf = appendTailChunk(outBuf, b, tailLines)
			hasMore = true
		}
		if b := decodeB64(snap.StderrB64); len(b) > 0 {
			errBuf = appendTailChunk(errBuf, b, tailLines)
			hasMore = true
		}
		outOff = snap.NextStdoutOffset
		errOff = snap.NextStderrOffset
		if done, code := checkLogsTerminal(snap, true, hasMore); done {
			flushTailBuffers(outBuf, errBuf, tailLines)
			return code
		}
		if !deadline.IsZero() && !time.Now().Before(deadline) {
			flushTailBuffers(outBuf, errBuf, tailLines)
			fmt.Fprintf(os.Stderr, "devctl job wait: timeout after %ds (job_id=%s state=%s); job continues in background\n",
				timeoutSec, jobID, snap.State)
			return 124
		}
		if !hasMore {
			time.Sleep(150 * time.Millisecond)
		}
	}
}

func decodeB64(s string) []byte {
	if s == "" {
		return nil
	}
	b, err := base64.StdEncoding.DecodeString(s)
	if err != nil {
		return nil
	}
	return b
}

func appendTailChunk(buf, chunk []byte, maxLines int) []byte {
	if maxLines <= 0 {
		return nil
	}
	buf = append(buf, chunk...)
	if bytes.Count(buf, []byte{'\n'}) > maxLines*4 {
		return trimTailLines(buf, maxLines)
	}
	return buf
}

func trimTailLines(b []byte, n int) []byte {
	if n <= 0 || len(b) == 0 {
		return nil
	}
	end := len(b)
	if b[end-1] == '\n' {
		end--
	}
	lines := 0
	for i := end - 1; i >= 0; i-- {
		if b[i] == '\n' {
			lines++
			if lines == n {
				return b[i+1:]
			}
		}
	}
	return b
}

func flushTailBuffers(outBuf, errBuf []byte, tailLines int) {
	if tailLines <= 0 {
		return
	}
	if out := trimTailLines(outBuf, tailLines); len(out) > 0 {
		_, _ = os.Stdout.Write(out)
	}
	if errOut := trimTailLines(errBuf, tailLines); len(errOut) > 0 {
		_, _ = os.Stderr.Write(errOut)
	}
}

func checkLogsTerminal(snap jobLogSnapshot, follow, hasMore bool) (bool, int) {
	if hasMore {
		return false, 0
	}
	if !follow {
		return true, 0
	}
	if snap.State != "running" {
		if snap.ExitCode == nil {
			return true, 1
		}
		return true, *snap.ExitCode
	}
	return false, 0
}

func writeJobChunks(outB64, errB64 string) bool {
	wrote := false
	if b := decodeB64(outB64); len(b) > 0 {
		_, _ = os.Stdout.Write(b)
		wrote = true
	}
	if b := decodeB64(errB64); len(b) > 0 {
		_, _ = os.Stderr.Write(b)
		wrote = true
	}
	return wrote
}

func jobCancel(args []string) int {
	if len(args) != 1 {
		fmt.Fprintln(os.Stderr, "devctl job cancel: usage: devctl job cancel <job_id>")
		return 1
	}
	status, raw, _, err := poolJSONRequestWithOp(http.MethodDelete, "/v1/jobs/"+args[0], nil, "job-cancel")
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl job cancel: %v\n", err)
		return 1
	}
	var doc struct {
		JobID string `json:"job_id"`
		State string `json:"state"`
	}
	if status != http.StatusOK || json.Unmarshal(raw, &doc) != nil {
		fmt.Fprintf(os.Stderr, "devctl job cancel: HTTP %d: %s\n", status, string(raw))
		return 1
	}
	fmt.Printf("job_id=%s state=%s\n", doc.JobID, doc.State)
	return 0
}
