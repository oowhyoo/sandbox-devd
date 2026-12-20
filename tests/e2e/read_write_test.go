package e2e_test

import (
	"bytes"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

func TestReadFileAndWriteFileE2E(t *testing.T) {
	env := setupRunEnv(t)
	projDir := filepath.Join(env.homeDir, "proj")
	if err := os.MkdirAll(projDir, 0o755); err != nil {
		t.Fatal(err)
	}

	// 1. write_file create via stdin with -C AFTER subcommand and missing parent dir
	secretPayload := "SECRET_BODY_DO_NOT_AUDIT\nline2\nline3\n"
	out, stderr, code := env.runDevctl([]byte(secretPayload), "write_file", "-C", projDir, "sub/note.txt")
	if code != 0 {
		t.Fatalf("write_file create failed: code=%d stderr=%s", code, stderr)
	}
	if !strings.Contains(string(out), "created") {
		t.Fatalf("unexpected write_file output: %s", out)
	}

	// 2. write_file rejects existing file without --overwrite / --append (409)
	_, stderr, code = env.runDevctl(nil, "-C", projDir, "write_file", "sub/note.txt", "--content", "nope\n")
	if code == 0 {
		t.Fatalf("expected conflict failure, got code=0")
	}
	got, _ := os.ReadFile(filepath.Join(projDir, "sub/note.txt"))
	if string(got) != secretPayload {
		t.Fatalf("conflict mutated file: %q", string(got))
	}

	// 3. write_file rejects --overwrite + --append together (exit 2)
	_, _, code = env.runDevctl(nil, "-C", projDir, "write_file", "sub/note.txt", "--overwrite", "--append", "--content", "x")
	if code != 2 {
		t.Fatalf("expected exit 2 for --overwrite+--append, got %d", code)
	}

	// 4. write_file --append via --content with -C BEFORE subcommand
	_, stderr, code = env.runDevctl(nil, "-C", projDir, "write_file", "sub/note.txt", "--append", "--content", "line4\n")
	if code != 0 {
		t.Fatalf("write_file append failed: code=%d stderr=%s", code, stderr)
	}

	// 5. write_file --overwrite via -f
	localSrc := filepath.Join(t.TempDir(), "src.txt")
	if err := os.WriteFile(localSrc, []byte("a\nb\nc\nd\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	_, stderr, code = env.runDevctl(nil, "write_file", "sub/note.txt", "-C", projDir, "--overwrite", "-f", localSrc)
	if code != 0 {
		t.Fatalf("write_file overwrite -f failed: code=%d stderr=%s", code, stderr)
	}

	// 6. read_file with --start-line / --end-line (no sha256, continuation hint)
	out, stderr, code = env.runDevctl(nil, "read_file", "-C", projDir, "sub/note.txt", "--start-line", "2", "--end-line", "3")
	if code != 0 {
		t.Fatalf("read_file failed: code=%d stderr=%s", code, stderr)
	}
	text := string(out)
	if strings.Contains(strings.ToLower(text), "sha256") {
		t.Fatalf("read_file must not include sha256: %s", text)
	}
	if !strings.Contains(text, "[sub/note.txt lines 2-3/4]") || !strings.Contains(text, "--start-line 4") || !strings.Contains(text, "2: b\n3: c\n") {
		t.Fatalf("unexpected read_file output:\n%s", text)
	}

	// 7. read_file with --offset continuation on >46 KiB file
	var bigBuf bytes.Buffer
	for i := 1; i <= 1200; i++ {
		fmt.Fprintf(&bigBuf, "L%04d %s\n", i, strings.Repeat("z", 80))
	}
	if err := os.WriteFile(filepath.Join(projDir, "big.txt"), bigBuf.Bytes(), 0o644); err != nil {
		t.Fatal(err)
	}
	out, stderr, code = env.runDevctl(nil, "-C", projDir, "read_file", "big.txt", "--start-line", "1", "--end-line", "800")
	if code != 0 {
		t.Fatalf("read_file big.txt failed: code=%d stderr=%s", code, stderr)
	}
	if !strings.Contains(string(out), "--offset ") {
		t.Fatalf("expected --offset continuation hint, got tail:\n%s", string(out[max(0, len(out)-200):]))
	}

	// 8. Concurrent write_file --append to same path
	const n = 10
	var wg sync.WaitGroup
	errs := make(chan string, n)
	for i := 0; i < n; i++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			_, se, c := env.runDevctl(nil, "-C", projDir, "write_file", "conc.log", "--append", "--content", fmt.Sprintf("w%02d\n", id))
			if c != 0 {
				errs <- fmt.Sprintf("worker %d code=%d stderr=%s", id, c, se)
			}
		}(i)
	}
	wg.Wait()
	close(errs)
	for e := range errs {
		t.Fatalf("concurrent write_file error: %s", e)
	}
	concRaw, _ := os.ReadFile(filepath.Join(projDir, "conc.log"))
	if gotLines := strings.Count(string(concRaw), "\n"); gotLines != n {
		t.Fatalf("expected %d lines in conc.log, got %d", n, gotLines)
	}

	// 9. PathGuard rejects escape (403) and missing token rejected (401)
	_, _, code = env.runDevctl(nil, "-C", projDir, "write_file", "../../escape.txt", "--content", "bad")
	if code == 0 {
		t.Fatalf("expected pathguard rejection on write_file")
	}
	req, _ := http.NewRequest(http.MethodPost, env.baseURL+"/v1/write", strings.NewReader(`{"path":"a.txt","content":"x"}`))
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("expected 401 without token, got %d", resp.StatusCode)
	}

	// 10. Audit log records op="write_file" with ZERO raw body leakage
	auditRaw, err := os.ReadFile(filepath.Join(env.homeDir, ".local", "share", "devd", "audit.jsonl"))
	if err != nil {
		t.Fatalf("read audit.jsonl: %v", err)
	}
	auditText := string(auditRaw)
	if !strings.Contains(auditText, `"op":"write_file"`) {
		t.Fatalf("expected op=write_file in audit.jsonl:\n%s", auditText)
	}
	if strings.Contains(auditText, "SECRET_BODY_DO_NOT_AUDIT") {
		t.Fatalf("audit.jsonl leaked raw write_file content!\n%s", auditText)
	}
}
