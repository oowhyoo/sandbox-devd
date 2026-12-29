package clientembed

import (
	"encoding/json"
	"net/http"
	"os"
	"os/user"
	"runtime"
	"slices"
	"strings"

	"devd/internal/auth"
)

var ServerVersion = "0.4.3-dev"

type HealthResponse struct {
	OK             bool     `json:"ok"`
	APIVersion     string   `json:"api_version"`
	ServerVersion  string   `json:"server_version"`
	OS             string   `json:"os"`
	Arch           string   `json:"arch"`
	Hostname       string   `json:"hostname"`
	User           string   `json:"user"`
	UID            int      `json:"uid"`
	DefaultCWD     string   `json:"default_cwd"`
	TokenExpiresAt *int64   `json:"token_expires_at"`
	ClientSHA256   string   `json:"client_sha256,omitempty"`
	IngressURLs    []string `json:"ingress_urls,omitempty"`
}

func currentShortUsername() string {
	if u, err := user.Current(); err == nil && u.Username != "" {
		if idx := strings.LastIndex(u.Username, `\`); idx >= 0 && idx+1 < len(u.Username) {
			return u.Username[idx+1:]
		}
		return u.Username
	}
	for _, k := range []string{"USER", "USERNAME"} {
		if v := os.Getenv(k); v != "" {
			return v
		}
	}
	return "unknown"
}

func NewHealthHandler(ingressURLs []string) http.HandlerFunc {
	advertised := slices.Clone(ingressURLs)
	return func(w http.ResponseWriter, r *http.Request) {
		writeHealthResponse(w, r, advertised)
	}
}

func HandleHealth(w http.ResponseWriter, r *http.Request) {
	writeHealthResponse(w, r, nil)
}

func writeHealthResponse(w http.ResponseWriter, r *http.Request, ingressURLs []string) {
	host, _ := os.Hostname()
	if host == "" {
		host = "unknown"
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		home = os.TempDir()
	}
	var expPtr *int64
	if claims := auth.ClaimsFromContext(r.Context()); claims != nil {
		expPtr = claims.ExpiresAt
	}
	q := r.URL.Query()
	_, clientSHA, _, _ := ClientSHA256ForTarget(q.Get("os"), q.Get("arch"))
	resp := HealthResponse{
		OK:             true,
		APIVersion:     "v1",
		ServerVersion:  ServerVersion,
		OS:             runtime.GOOS,
		Arch:           runtime.GOARCH,
		Hostname:       host,
		User:           currentShortUsername(),
		UID:            os.Getuid(),
		DefaultCWD:     home,
		TokenExpiresAt: expPtr,
		ClientSHA256:   clientSHA,
		IngressURLs:    ingressURLs,
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(resp)
}
