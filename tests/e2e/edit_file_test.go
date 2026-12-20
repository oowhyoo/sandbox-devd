package e2e_test

import (
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

func TestEditFileE2E(t *testing.T) {
	env := setupRunEnv(t)
	projDir := filepath.Join(env.homeDir, "proj")
	if err := os.MkdirAll(projDir, 0o755); err != nil {
		t.Fatal(err)
	}
	samplePath := filepath.Join(projDir, "sample.txt")
	var sampleBuf strings.Builder
	for i := 1; i <= 30; i++ {
		fmt.Fprintf(&sampleBuf, "line %02d value_%02d\n", i, i)
	}
	if err := os.WriteFile(samplePath, []byte(sampleBuf.String()), 0o644); err != nil {
		t.Fatal(err)
	}

	// 1. Inline --dry-run does not mutate file.
	out, stderr, code := env.runDevctl(nil, "edit_file", "-C", projDir, "sample.txt", "--target", "line 02 value_02", "--replacement", "line 02 SECRET_REPL", "--dry-run")
	if code != 0 {
		t.Fatalf("dry-run failed: code=%d stderr=%s", code, stderr)
	}
	if !strings.Contains(string(out), "[dry-run]") || !strings.Contains(string(out), "+line 02 SECRET_REPL") {
		t.Fatalf("unexpected dry-run output:\n%s", out)
	}
	raw, _ := os.ReadFile(samplePath)
	if strings.Contains(string(raw), "SECRET_REPL") {
		t.Fatalf("dry-run mutated sample.txt")
	}

	// 2. Inline live edit with -C before subcommand.
	out, stderr, code = env.runDevctl(nil, "-C", projDir, "edit_file", "sample.txt", "--target", "line 02 value_02", "--replacement", "line 02 SECRET_REPL")
	if code != 0 {
		t.Fatalf("inline edit failed: code=%d stderr=%s", code, stderr)
	}
	if !strings.Contains(string(out), "-line 02 value_02") || !strings.Contains(string(out), "+line 02 SECRET_REPL") {
		t.Fatalf("unexpected inline diff:\n%s", out)
	}

	// 3. Multi-block SEARCH/REPLACE via stdin.
	sr := strings.Join([]string{
		"<<<<<<< SEARCH",
		"line 05 value_05",
		"=======",
		"line 05 updated_05",
		">>>>>>> REPLACE",
		"<<<<<<< SEARCH",
		"line 10 value_10",
		"=======",
		"line 10 updated_10",
		">>>>>>> REPLACE",
		"",
	}, "\n")
	out, stderr, code = env.runDevctl([]byte(sr), "edit_file", "-C", projDir, "sample.txt")
	if code != 0 {
		t.Fatalf("stdin SEARCH/REPLACE failed: code=%d stderr=%s", code, stderr)
	}
	raw, _ = os.ReadFile(samplePath)
	if !strings.Contains(string(raw), "updated_05") || !strings.Contains(string(raw), "updated_10") {
		t.Fatalf("expected multi-block updates in sample.txt:\n%s", raw)
	}

	// 4. Malformed SEARCH/REPLACE and empty --target exit 2.
	_, _, code = env.runDevctl([]byte("<<<<<<< SEARCH\nfoo\n"), "-C", projDir, "edit_file", "sample.txt")
	if code != 2 {
		t.Fatalf("expected exit 2 for malformed block, got %d", code)
	}
	_, _, code = env.runDevctl(nil, "-C", projDir, "edit_file", "sample.txt", "--target", "", "--replacement", "x")
	if code != 2 {
		t.Fatalf("expected exit 2 for empty --target, got %d", code)
	}

	// 5. Mismatch returns HTTP 422 with ±10 numbered lines in stderr/JSON.
	_, stderr, code = env.runDevctl(nil, "-C", projDir, "edit_file", "sample.txt", "--target", "line 20 WRONG_VAL", "--replacement", "nope")
	if code != 1 {
		t.Fatalf("expected exit 1 on mismatch, got %d", code)
	}
	if !strings.Contains(string(stderr), "20: line 20 value_20") {
		t.Fatalf("expected nearest snippet containing line 20, got:\n%s", stderr)
	}

	// 6. Ambiguity returns HTTP 409 with matched line numbers; --all succeeds.
	dupPath := filepath.Join(projDir, "dup.txt")
	_ = os.WriteFile(dupPath, []byte("a\nrepeat\nb\nrepeat\nc\n"), 0o644)
	_, stderr, code = env.runDevctl(nil, "-C", projDir, "edit_file", "dup.txt", "--target", "repeat", "--replacement", "once")
	if code != 1 || !strings.Contains(string(stderr), "2") || !strings.Contains(string(stderr), "4") {
		t.Fatalf("expected 409 ambiguity mentioning lines 2 and 4, got code=%d stderr=%s", code, stderr)
	}
	_, stderr, code = env.runDevctl(nil, "-C", projDir, "edit_file", "dup.txt", "--target", "repeat", "--replacement", "once", "--all")
	if code != 0 {
		t.Fatalf("expected --all to succeed, got code=%d stderr=%s", code, stderr)
	}

	// 7. Parallel distinct files: failure in B does not roll back A.
	aPath := filepath.Join(projDir, "a.txt")
	bPath := filepath.Join(projDir, "b.txt")
	_ = os.WriteFile(aPath, []byte("alpha\n"), 0o644)
	_ = os.WriteFile(bPath, []byte("beta\n"), 0o644)
	var wg sync.WaitGroup
	var codeA, codeB int
	wg.Add(2)
	go func() {
		defer wg.Done()
		_, _, codeA = env.runDevctl(nil, "-C", projDir, "edit_file", "a.txt", "--target", "alpha", "--replacement", "ALPHA")
	}()
	go func() {
		defer wg.Done()
		_, _, codeB = env.runDevctl(nil, "-C", projDir, "edit_file", "b.txt", "--target", "missing", "--replacement", "BETA")
	}()
	wg.Wait()
	if codeA != 0 || codeB == 0 {
		t.Fatalf("expected A=0 B!=0, got A=%d B=%d", codeA, codeB)
	}
	aRaw, _ := os.ReadFile(aPath)
	bRaw, _ := os.ReadFile(bPath)
	if string(aRaw) != "ALPHA\n" || string(bRaw) != "beta\n" {
		t.Fatalf("unexpected distinct parallel results: a=%q b=%q", aRaw, bRaw)
	}

	// 8. Parallel same-file serialization under -race.
	concPath := filepath.Join(projDir, "conc.txt")
	var concBuf strings.Builder
	for i := 0; i < 8; i++ {
		fmt.Fprintf(&concBuf, "k%d=old\n", i)
	}
	_ = os.WriteFile(concPath, []byte(concBuf.String()), 0o644)
	errs := make(chan string, 8)
	for i := 0; i < 8; i++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			_, se, c := env.runDevctl(nil, "-C", projDir, "edit_file", "conc.txt", "--target", fmt.Sprintf("k%d=old", id), "--replacement", fmt.Sprintf("k%d=new", id))
			if c != 0 {
				errs <- fmt.Sprintf("worker %d code=%d stderr=%s", id, c, se)
			}
		}(i)
	}
	wg.Wait()
	close(errs)
	for e := range errs {
		t.Fatalf("same-file parallel edit failed: %s", e)
	}
	cRaw, _ := os.ReadFile(concPath)
	for i := 0; i < 8; i++ {
		if !strings.Contains(string(cRaw), fmt.Sprintf("k%d=new", i)) {
			t.Fatalf("lost update for k%d:\n%s", i, cRaw)
		}
	}

	// 9. PathGuard (403) and Unauthorized (401) checks.
	_, _, code = env.runDevctl(nil, "-C", projDir, "edit_file", "../../escape.txt", "--target", "a", "--replacement", "b")
	if code == 0 {
		t.Fatalf("expected pathguard rejection")
	}
	req, _ := http.NewRequest(http.MethodPost, env.baseURL+"/v1/edit", strings.NewReader(`{"path":"a.txt","edits":[{"target":"a","replacement":"b"}]}`))
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 without token, got %d", resp.StatusCode)
	}

	// 10. Direct HTTP 422 JSON contract check.
	editBody, _ := json.Marshal(map[string]any{
		"cwd":   projDir,
		"path":  "sample.txt",
		"edits": []map[string]any{{"target": "line 20 WRONG_VAL", "replacement": "nope"}},
	})
	httpReq, _ := http.NewRequest(http.MethodPost, env.baseURL+"/v1/edit", strings.NewReader(string(editBody)))
	httpReq.Header.Set("Content-Type", "application/json")
	httpReq.Header.Set("Authorization", "Bearer "+env.token)
	httpResp, err := http.DefaultClient.Do(httpReq)
	if err != nil {
		t.Fatal(err)
	}
	defer httpResp.Body.Close()
	if httpResp.StatusCode != http.StatusUnprocessableEntity {
		t.Fatalf("expected HTTP 422, got %d", httpResp.StatusCode)
	}
	var payload map[string]any
	if err := json.NewDecoder(httpResp.Body).Decode(&payload); err != nil {
		t.Fatal(err)
	}
	if payload["nearest_start_line"] == nil || payload["nearest_snippet"] == nil {
		t.Fatalf("missing nearest diagnostic fields in 422 payload: %+v", payload)
	}

	// 11. Audit log records op="edit_file" with compact metadata and zero secret leakage.
	auditRaw, err := os.ReadFile(filepath.Join(env.homeDir, ".local", "share", "devd", "audit.jsonl"))
	if err != nil {
		t.Fatalf("read audit.jsonl: %v", err)
	}
	auditText := string(auditRaw)
	if !strings.Contains(auditText, `"op":"edit_file"`) {
		t.Fatalf("expected op=edit_file in audit.jsonl:\n%s", auditText)
	}
	if strings.Contains(auditText, "SECRET_REPL") {
		t.Fatalf("audit.jsonl leaked raw replacement text!\n%s", auditText)
	}
}
