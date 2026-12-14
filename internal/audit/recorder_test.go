package audit

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
)

func TestRecorderRotationAndConcurrency(t *testing.T) {
	dir := t.TempDir()
	logPath := filepath.Join(dir, "audit.jsonl")
	t.Setenv("DEVD_AUDIT_MAX_BYTES", "512")

	rec := NewRecorder(logPath, "0.3.0+test")
	var wg sync.WaitGroup
	for g := 0; g < 4; g++ {
		wg.Add(1)
		go func(worker int) {
			defer wg.Done()
			for i := 0; i < 15; i++ {
				rec.Append(Event{
					TS:      "2026-12-12T00:00:00Z",
					SID:     fmt.Sprintf("deadbeef0000%02d%02d", worker, i),
					Seq:     i + 1,
					CVer:    "0.3.0+test",
					SVer:    "0.3.0+test",
					Op:      "run-shell",
					CmdHead: strings.Repeat("x", 100),
				})
			}
		}(g)
	}
	wg.Wait()

	for _, name := range []string{logPath, logPath + ".1", logPath + ".2", logPath + ".3", logPath + ".4"} {
		info, err := os.Stat(name)
		if err != nil {
			t.Fatalf("expected rotated file %s to exist: %v", name, err)
		}
		if runtime.GOOS != "windows" && info.Mode().Perm() != 0o600 {
			t.Fatalf("expected 0600 mode on %s, got %o", name, info.Mode().Perm())
		}
	}
	if _, err := os.Stat(logPath + ".5"); !os.IsNotExist(err) {
		t.Fatalf("expected at most .4 backup files, but .5 exists")
	}
}

func TestRedactTextAndLegacyMeta(t *testing.T) {
	in := strings.Join([]string{
		"curl -H 'Authorization: " + "Bea" + "rer topsecret'",
		"dvk1_" + "1234abcd",
		"dvt1." + "abc.def",
		"TOK" + "EN=myval",
		"PASS" + "WORD='pw'",
	}, " ")
	out := RedactText(in)
	for _, bad := range []string{"topsecret", "1234abcd", "abc.def", "myval", "pw"} {
		if strings.Contains(out, bad) {
			t.Fatalf("redaction failed for %q in %q", bad, out)
		}
	}

	extra := `PI_KEY_9527="sk-8QeO2dx1q53PXxnNavYV3U2" --api-key supersecret ghp_1234567890abcdef1234 monkey=1 https://example.com`
	redExtra := RedactText(extra)
	for _, bad := range []string{"sk-8QeO2dx1q53PXxnNavYV3U2", "supersecret", "ghp_1234567890abcdef1234"} {
		if strings.Contains(redExtra, bad) {
			t.Fatalf("structural redaction failed for %q in %q", bad, redExtra)
		}
	}
	for _, keep := range []string{"monkey=1", "https://example.com"} {
		if !strings.Contains(redExtra, keep) {
			t.Fatalf("structural redaction over-redacted %q in %q", keep, redExtra)
		}
	}

	req := httptest.NewRequest(http.MethodGet, "/v1/health", nil)
	meta := parseMeta("", req)
	if meta.SID != "unknown" || meta.CVer != "legacy" || !shouldSkipAudit(req, meta) {
		t.Fatalf("unexpected legacy health meta: %+v", meta)
	}
	statusMeta := parseMeta("sid=abc12345&op=status", req)
	if shouldSkipAudit(req, statusMeta) {
		t.Fatalf("explicit status should not be skipped")
	}
}

func TestExtractContextDocsNestedNodes(t *testing.T) {
	cmd := "cat ~/AGENTS.md ~/projects/server-config/docs/nodes/win/README.md ~/projects/server-config/docs/nodes/openwrt/openclash-tuning.md docs/nodes/android.md"
	got := extractContextDocs(cmd)
	want := []string{
		"AGENTS.md",
		"docs/nodes/win/README.md",
		"docs/nodes/openwrt/openclash-tuning.md",
		"docs/nodes/android.md",
	}
	if len(got) != len(want) {
		t.Fatalf("extractContextDocs got %v, want %v", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("extractContextDocs[%d] = %q, want %q", i, got[i], want[i])
		}
	}
	if !hasNodesDocUpTo([]parsedEvent{{Event: Event{ContextDocs: got}}}, 0) {
		t.Fatalf("expected nested docs/nodes/<node>/README.md to satisfy progressive compliance")
	}
}

func TestShouldSkipPostAuditAndExtractTools(t *testing.T) {
	reqZero := httptest.NewRequest(http.MethodGet, "/v1/jobs/j1/logs?stdout_offset=0&stderr_offset=0", nil)
	reqOff := httptest.NewRequest(http.MethodGet, "/v1/jobs/j1/logs?stdout_offset=128&stderr_offset=0", nil)

	if !shouldSkipPostAudit(reqZero, Event{Op: "job-logs-poll", HTTPStatus: 200}) {
		t.Fatalf("expected 200 job-logs-poll to be skipped")
	}
	if shouldSkipPostAudit(reqZero, Event{Op: "job-logs-poll", HTTPStatus: 404}) {
		t.Fatalf("expected 404 job-logs-poll to be kept")
	}
	if shouldSkipPostAudit(reqZero, Event{Op: "job-logs", HTTPStatus: 200}) {
		t.Fatalf("expected initial job-logs at offset 0 to be kept")
	}
	if !shouldSkipPostAudit(reqOff, Event{Op: "job-logs", HTTPStatus: 200}) {
		t.Fatalf("expected legacy non-zero-offset job-logs poll to be skipped")
	}

	script := "set -euo pipefail\nfor f in a b; do\npython3 - << 'PY'\nimport json\nprint(json.dumps({}))\nPY\ndone\ngit status\n"
	tools := extractTools(nil, script)
	for _, bad := range []string{"set", "for", "import", "done"} {
		for _, got := range tools {
			if got == bad {
				t.Fatalf("extractTools should not include %q, got %v", bad, tools)
			}
		}
	}
	if len(tools) != 2 || tools[0] != "python3" || tools[1] != "git" {
		t.Fatalf("extractTools got %v, want [python3 git]", tools)
	}
}
