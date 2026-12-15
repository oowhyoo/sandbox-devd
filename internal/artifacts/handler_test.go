package artifacts

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"testing"

	"devd/internal/pathguard"
)

func TestHandlePutReturnsConflictWhenParentIsFile(t *testing.T) {
	home := t.TempDir()
	worktreeDir := filepath.Join(home, "repo-wt")
	if err := os.MkdirAll(worktreeDir, 0o755); err != nil {
		t.Fatalf("mkdir worktree: %v", err)
	}
	// Simulate a git worktree where .git is a regular file rather than a directory.
	gitFile := filepath.Join(worktreeDir, ".git")
	if err := os.WriteFile(gitFile, []byte("gitdir: /tmp/main/.git/worktrees/wt\n"), 0o644); err != nil {
		t.Fatalf("write .git file: %v", err)
	}

	guard, err := pathguard.New(home, []string{home})
	if err != nil {
		t.Fatalf("pathguard.New: %v", err)
	}
	h := NewHandler(guard)

	payload := []byte("commit message\n")
	sum := sha256.Sum256(payload)
	target := filepath.Join("repo-wt", ".git", "COMMIT_MSG")
	req := httptest.NewRequest(http.MethodPut, "/v1/artifacts?path="+url.QueryEscape(target), bytes.NewReader(payload))
	req.Header.Set("X-Content-Sha256", hex.EncodeToString(sum[:]))
	rec := httptest.NewRecorder()

	h.HandlePut(rec, req)

	if rec.Code != http.StatusConflict {
		t.Fatalf("status = %d, want %d (body=%s)", rec.Code, http.StatusConflict, rec.Body.String())
	}
	var errResp struct {
		Error struct {
			Code string `json:"code"`
		} `json:"error"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &errResp); err != nil {
		t.Fatalf("decode error json: %v", err)
	}
	if errResp.Error.Code != "ERR_CONFLICT" {
		t.Fatalf("error.code = %q, want %q", errResp.Error.Code, "ERR_CONFLICT")
	}
}
