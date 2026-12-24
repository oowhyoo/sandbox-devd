package patch

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"

	"devd/internal/audit"
)

func TestPermissionErrorMapsToForbidden(t *testing.T) {
	wrapped := &ApplyError{Kind: ErrKindIO, Err: fmt.Errorf("open secret: %w", os.ErrPermission)}
	if got := applyErrToFileErr(wrapped); got != audit.FileErrForbidden {
		t.Fatalf("applyErrToFileErr = %q, want %q", got, audit.FileErrForbidden)
	}
	rec := httptest.NewRecorder()
	writeApplyError(rec, wrapped)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("status = %d, want %d", rec.Code, http.StatusForbidden)
	}
}
