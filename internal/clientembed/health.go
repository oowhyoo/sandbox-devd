package clientembed

import (
	"encoding/json"
	"net/http"
	"os"
	"os/user"

	"devd/internal/auth"
)

const ServerVersion = "0.2.0"

type HealthResponse struct {
	OK             bool   `json:"ok"`
	APIVersion     string `json:"api_version"`
	ServerVersion  string `json:"server_version"`
	Hostname       string `json:"hostname"`
	User           string `json:"user"`
	UID            int    `json:"uid"`
	DefaultCWD     string `json:"default_cwd"`
	TokenExpiresAt *int64 `json:"token_expires_at"`
	ClientSHA256   string `json:"client_sha256,omitempty"`
}

func HandleHealth(w http.ResponseWriter, r *http.Request) {
	host, _ := os.Hostname()
	if host == "" {
		host = "unknown"
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		home = "/tmp"
	}
	username := os.Getenv("USER")
	if u, err := user.Current(); err == nil && u.Username != "" {
		username = u.Username
	}
	if username == "" {
		username = "unknown"
	}
	var expPtr *int64
	if claims := auth.ClaimsFromContext(r.Context()); claims != nil {
		expPtr = claims.ExpiresAt
	}
	_, clientSHA, _, _ := CurrentClientSHA256()
	resp := HealthResponse{
		OK:             true,
		APIVersion:     "v1",
		ServerVersion:  ServerVersion,
		Hostname:       host,
		User:           username,
		UID:            os.Getuid(),
		DefaultCWD:     home,
		TokenExpiresAt: expPtr,
		ClientSHA256:   clientSHA,
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	_ = json.NewEncoder(w).Encode(resp)
}
