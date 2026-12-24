package artifacts

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
)

func TestArtifactPermissionErrorsMapToForbidden(t *testing.T) {
	permErr := fmt.Errorf("mkdir /protected: %w", os.ErrPermission)

	rec1 := httptest.NewRecorder()
	writeMkdirError(rec1, permErr)
	if rec1.Code != http.StatusForbidden || !strings.Contains(rec1.Body.String(), "ERR_PERMISSION_DENIED") {
		t.Fatalf("writeMkdirError = %d %s, want 403 ERR_PERMISSION_DENIED", rec1.Code, rec1.Body.String())
	}

	rec2 := httptest.NewRecorder()
	writeArchiveError(rec2, permErr)
	if rec2.Code != http.StatusForbidden || !strings.Contains(rec2.Body.String(), "ERR_PERMISSION_DENIED") {
		t.Fatalf("writeArchiveError = %d %s, want 403 ERR_PERMISSION_DENIED", rec2.Code, rec2.Body.String())
	}
}
