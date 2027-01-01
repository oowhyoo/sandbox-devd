package audit

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestShouldSkipPostAuditReadFileWaitPoll(t *testing.T) {
	reqPoll := httptest.NewRequest(http.MethodGet, "http://devd/v1/read?path=out.json&wait_poll=1", nil)
	if !shouldSkipPostAudit(reqPoll, Event{Op: "read_file", HTTPStatus: http.StatusNotFound, ExitCode: 1}) {
		t.Fatalf("expected 404 read_file with wait_poll=1 to be skipped")
	}
	if shouldSkipPostAudit(reqPoll, Event{Op: "read_file", HTTPStatus: http.StatusOK, ExitCode: 0}) {
		t.Fatalf("expected 200 read_file with wait_poll=1 to be kept")
	}
	if shouldSkipPostAudit(reqPoll, Event{Op: "read_file", HTTPStatus: http.StatusForbidden, ExitCode: 1}) {
		t.Fatalf("expected 403 read_file with wait_poll=1 to be kept")
	}

	reqSingle := httptest.NewRequest(http.MethodGet, "http://devd/v1/read?path=out.json", nil)
	if shouldSkipPostAudit(reqSingle, Event{Op: "read_file", HTTPStatus: http.StatusNotFound, ExitCode: 1}) {
		t.Fatalf("expected 404 read_file without wait_poll=1 to be kept")
	}
}
