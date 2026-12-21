package e2e_test

import (
	"encoding/json"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"

	"devd/internal/audit"
)

func TestAuthDenialAuditedWithoutTelemetryParsing(t *testing.T) {
	t.Setenv("XDG_CACHE_HOME", t.TempDir())
	env := setupRunEnv(t)
	auditPath := filepath.Join(env.homeDir, ".local", "share", "devd", "audit.jsonl")

	// First send one valid authenticated request so server metrics are non-empty.
	_, stderr, code := env.runDevctl(nil, "echo ok")
	if code != 0 {
		t.Fatalf("valid devctl run failed: code=%d stderr=%s", code, stderr)
	}

	const badToken = "e2e-invalid-token-canary-777"
	const telemetryPayload = "eyJ2IjoxLCJpdGVtcyI6W3siaWQiOiJ0ZWFwLTEiLCJrIjoiZmFpbHVyZSIsIm9wIjoicnVuIiwiZXJyX2NhdCI6Im5ldHdvcmsifV19"
	req, err := http.NewRequest(http.MethodPost, env.baseURL+"/devd/v1/runs?secret=querycanary", nil)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	req.Header.Set("Authorization", "Bearer "+badToken)
	req.Header.Set("X-Devctl-Telemetry", telemetryPayload)
	req.Header.Set("CF-Connecting-IP", "203.0.113.55")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("do request: %v", err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401, got %d", resp.StatusCode)
	}

	raw, err := os.ReadFile(auditPath)
	if err != nil {
		t.Fatalf("read audit.jsonl: %v", err)
	}
	logText := string(raw)
	if strings.Contains(logText, badToken) || strings.Contains(logText, "querycanary") || strings.Contains(logText, "teap-1") || strings.Contains(logText, `"client_failure"`) {
		t.Fatalf("audit.jsonl leaked unauthorized secret or parsed telemetry:\n%s", logText)
	}
	if !strings.Contains(logText, `"record_kind":"auth_denied"`) || !strings.Contains(logText, `"client_ip":"203.0.113.55"`) || !strings.Contains(logText, `"path_class":"/v1/runs"`) {
		t.Fatalf("audit.jsonl missing expected auth_denied entry:\n%s", logText)
	}

	bin := buildDevdBinary(t)
	jsonOut, err := exec.Command(bin, "audit", "--log", auditPath, "--json").CombinedOutput()
	if err != nil {
		t.Fatalf("devd audit --json failed: %v\n%s", err, string(jsonOut))
	}
	var rep audit.Report
	if err := json.Unmarshal(jsonOut, &rep); err != nil {
		t.Fatalf("unmarshal audit report: %v\n%s", err, string(jsonOut))
	}
	if rep.TotalEvents != 1 {
		t.Fatalf("TotalEvents = %d, want 1", rep.TotalEvents)
	}
	if rep.Observability.AuthDenied != 1 {
		t.Fatalf("Observability.AuthDenied = %d, want 1", rep.Observability.AuthDenied)
	}

	txtOut, err := exec.Command(bin, "audit", "--log", auditPath).CombinedOutput()
	if err != nil {
		t.Fatalf("devd audit text failed: %v\n%s", err, string(txtOut))
	}
	if !strings.Contains(string(txtOut), "[observability]") || !strings.Contains(string(txtOut), "auth_denied=1") {
		t.Fatalf("devd audit text missing [observability] auth_denied=1:\n%s", string(txtOut))
	}
}
