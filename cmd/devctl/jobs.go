package main

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"time"
)

func cmdJob(args []string) int {
	if len(args) == 0 {
		fmt.Fprintln(os.Stderr, "devctl job: usage: devctl job <start|list|logs|cancel>")
		return 2
	}
	switch args[0] {
	case "start":
		return jobStart(args[1:])
	case "list":
		return jobList()
	case "logs":
		return jobLogs(args[1:])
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
		return streamJobLogs(doc.JobID, true, "devctl job start")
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

func parseJobLogsArgs(args []string) (string, bool, error) {
	follow := false
	var pos []string
	for _, a := range args {
		if a == "--follow" || a == "-f" {
			follow = true
		} else {
			pos = append(pos, a)
		}
	}
	if len(pos) != 1 {
		return "", false, fmt.Errorf("usage: devctl job logs <job_id> [--follow]")
	}
	return pos[0], follow, nil
}

type jobLogSnapshot struct {
	State            string `json:"state"`
	ExitCode         *int   `json:"exit_code"`
	StdoutB64        string `json:"stdout_b64"`
	StderrB64        string `json:"stderr_b64"`
	NextStdoutOffset int64  `json:"next_stdout_offset"`
	NextStderrOffset int64  `json:"next_stderr_offset"`
}

func fetchJobLogSnapshot(jobID string, outOff, errOff int64) (jobLogSnapshot, error) {
	var snap jobLogSnapshot
	path := fmt.Sprintf("/v1/jobs/%s?stdout_offset=%d&stderr_offset=%d", jobID, outOff, errOff)
	status, raw, _, err := poolJSONRequestWithOp(http.MethodGet, path, nil, "job-logs")
	if err != nil {
		return snap, err
	}
	if status != http.StatusOK || json.Unmarshal(raw, &snap) != nil {
		return snap, fmt.Errorf("HTTP %d: %s", status, string(raw))
	}
	return snap, nil
}

func jobLogs(args []string) int {
	jobID, follow, err := parseJobLogsArgs(args)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl job logs: %v\n", err)
		return 1
	}
	return streamJobLogs(jobID, follow, "devctl job logs")
}

func streamJobLogs(jobID string, follow bool, errPrefix string) int {
	var outOff, errOff int64
	for {
		snap, err := fetchJobLogSnapshot(jobID, outOff, errOff)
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
		if !hasMore {
			time.Sleep(150 * time.Millisecond)
		}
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
	if outB64 != "" {
		if b, err := base64.StdEncoding.DecodeString(outB64); err == nil && len(b) > 0 {
			_, _ = os.Stdout.Write(b)
			wrote = true
		}
	}
	if errB64 != "" {
		if b, err := base64.StdEncoding.DecodeString(errB64); err == nil && len(b) > 0 {
			_, _ = os.Stderr.Write(b)
			wrote = true
		}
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
