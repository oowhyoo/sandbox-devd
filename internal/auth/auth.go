package auth

import (
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode"

	"devd/internal/config"
)

const (
	MaxTokenTTL           = 7 * 24 * time.Hour
	unauthLogIntervalNs   = int64(5 * time.Second)
	maxUnauthLogPathRunes = 128
)

type Claims struct {
	ExpiresAt *int64
}

type ctxKey struct{}

func ClaimsFromContext(ctx context.Context) *Claims {
	c, _ := ctx.Value(ctxKey{}).(*Claims)
	return c
}

func IssueToken(hmacSecretHex string, ttl time.Duration, now time.Time) (string, error) {
	if ttl <= 0 || ttl > MaxTokenTTL {
		return "", fmt.Errorf("ttl %s out of range (must be > 0 and <= 168h)", ttl)
	}
	secret, err := hex.DecodeString(hmacSecretHex)
	if err != nil || len(secret) != 32 {
		return "", errors.New("invalid hmac_secret_hex")
	}
	nonce := make([]byte, 16)
	if _, err := rand.Read(nonce); err != nil {
		return "", fmt.Errorf("generate nonce: %w", err)
	}
	expUnix := now.Add(ttl).Unix()
	nonceHex := hex.EncodeToString(nonce)
	signingInput := fmt.Sprintf("dvt1.%d.%s", expUnix, nonceHex)
	sigHex := computeHMACHex(secret, signingInput)
	return signingInput + "." + sigHex, nil
}

func computeHMACHex(secret []byte, payload string) string {
	mac := hmac.New(sha256.New, secret)
	_, _ = mac.Write([]byte(payload))
	return hex.EncodeToString(mac.Sum(nil))
}

func VerifyBearerHeader(headerVal, hmacSecretHex, staticSHA256 string, now time.Time) (*Claims, error) {
	const prefix = "Bearer "
	if !strings.HasPrefix(headerVal, prefix) {
		return nil, errors.New("missing Bearer token")
	}
	tok := strings.TrimSpace(strings.TrimPrefix(headerVal, prefix))
	if tok == "" {
		return nil, errors.New("empty Bearer token")
	}
	if strings.HasPrefix(tok, "dvt1.") {
		return verifySessionToken(tok, hmacSecretHex, now)
	}
	return verifyStaticToken(tok, staticSHA256)
}

func verifySessionToken(tok, hmacSecretHex string, now time.Time) (*Claims, error) {
	parts := strings.Split(tok, ".")
	if len(parts) != 4 {
		return nil, errors.New("malformed dvt1 token")
	}
	expUnix, err := strconv.ParseInt(parts[1], 10, 64)
	if err != nil || len(parts[2]) < 16 {
		return nil, errors.New("invalid dvt1 token fields")
	}
	secret, err := hex.DecodeString(hmacSecretHex)
	if err != nil || len(secret) != 32 {
		return nil, errors.New("invalid server secret")
	}
	gotSig, err := hex.DecodeString(parts[3])
	if err != nil {
		return nil, errors.New("invalid signature hex")
	}
	mac := hmac.New(sha256.New, secret)
	_, _ = mac.Write([]byte("dvt1." + parts[1] + "." + parts[2]))
	expectedSig := mac.Sum(nil)
	if !hmac.Equal(gotSig, expectedSig) {
		return nil, errors.New("token signature mismatch")
	}
	if now.Unix() >= expUnix {
		return nil, errors.New("token expired")
	}
	return &Claims{ExpiresAt: &expUnix}, nil
}

func verifyStaticToken(tok, staticSHA256 string) (*Claims, error) {
	if len(staticSHA256) != 64 {
		return nil, errors.New("unauthorized token")
	}
	expected, err := hex.DecodeString(staticSHA256)
	if err != nil {
		return nil, errors.New("invalid static token hash")
	}
	sum := sha256.Sum256([]byte(tok))
	if subtle.ConstantTimeCompare(sum[:], expected) != 1 {
		return nil, errors.New("static token mismatch")
	}
	return &Claims{ExpiresAt: nil}, nil
}

type DynamicVerifier struct {
	cfgPath          string
	allowNonLoopback bool

	mu       sync.RWMutex
	fileInfo os.FileInfo
	cfg      *config.Config
}

func NewDynamicVerifier(cfgPath string, allowNonLoopback bool) (*DynamicVerifier, error) {
	info, err := os.Stat(cfgPath)
	if err != nil {
		return nil, err
	}
	cfg, err := config.Load(cfgPath, allowNonLoopback)
	if err != nil {
		return nil, err
	}
	return &DynamicVerifier{
		cfgPath:          cfgPath,
		allowNonLoopback: allowNonLoopback,
		fileInfo:         info,
		cfg:              cfg,
	}, nil
}

func (v *DynamicVerifier) currentSecrets() (string, string, error) {
	curInfo, err := os.Stat(v.cfgPath)
	if err != nil {
		return "", "", err
	}
	v.mu.RLock()
	same := v.fileInfo != nil && os.SameFile(v.fileInfo, curInfo) && v.fileInfo.ModTime().Equal(curInfo.ModTime())
	if same {
		hmacHex, staticHex := v.cfg.HMACSecretHex, v.cfg.StaticTokenSHA256
		v.mu.RUnlock()
		return hmacHex, staticHex, nil
	}
	v.mu.RUnlock()

	v.mu.Lock()
	defer v.mu.Unlock()
	cfg, err := config.Load(v.cfgPath, v.allowNonLoopback)
	if err != nil {
		return "", "", err
	}
	v.fileInfo = curInfo
	v.cfg = cfg
	return cfg.HMACSecretHex, cfg.StaticTokenSHA256, nil
}

type DenialEvent struct {
	Status    int
	Reason    string
	PathClass string
	ClientIP  string
}

type DenialHandler func(DenialEvent)

func Middleware(v *DynamicVerifier, next http.Handler) http.Handler {
	return MiddlewareWithAudit(v, nil, next)
}

func MiddlewareWithAudit(v *DynamicVerifier, onDenial DenialHandler, next http.Handler) http.Handler {
	var lastLogNs atomic.Int64
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hmacHex, staticHex, err := v.currentSecrets()
		if err != nil {
			handleUnauthorizedRateLimited(&lastLogNs, onDenial, r, "invalid server auth state")
			WriteError(w, http.StatusUnauthorized, "ERR_UNAUTHORIZED", "invalid server auth state")
			return
		}
		claims, err := VerifyBearerHeader(r.Header.Get("Authorization"), hmacHex, staticHex, time.Now())
		if err != nil {
			handleUnauthorizedRateLimited(&lastLogNs, onDenial, r, err.Error())
			WriteError(w, http.StatusUnauthorized, "ERR_UNAUTHORIZED", err.Error())
			return
		}
		ctx := context.WithValue(r.Context(), ctxKey{}, claims)
		next.ServeHTTP(w, r.WithContext(ctx))
	})
}

func handleUnauthorizedRateLimited(lastNs *atomic.Int64, onDenial DenialHandler, r *http.Request, reason string) {
	now := time.Now().UnixNano()
	prev := lastNs.Load()
	if prev != 0 && now-prev < unauthLogIntervalNs {
		return
	}
	if !lastNs.CompareAndSwap(prev, now) {
		return
	}
	clientIP := forwardedClientIP(r)
	safePath := sanitizeLogPath(r.URL.Path)
	if clientIP != "" {
		fmt.Fprintf(os.Stderr, "devd: unauthorized request remote=%s client_ip=%s path=%s reason=%s\n", r.RemoteAddr, clientIP, safePath, reason)
	} else {
		fmt.Fprintf(os.Stderr, "devd: unauthorized request remote=%s path=%s reason=%s\n", r.RemoteAddr, safePath, reason)
	}
	if onDenial != nil {
		onDenial(DenialEvent{
			Status:    http.StatusUnauthorized,
			Reason:    classifyAuthReason(reason),
			PathClass: classifyPath(r.URL.Path),
			ClientIP:  clientIP,
		})
	}
}

func sanitizeLogPath(raw string) string {
	var b strings.Builder
	b.Grow(min(len(raw), maxUnauthLogPathRunes+3))
	count := 0
	for _, r := range raw {
		if count >= maxUnauthLogPathRunes {
			b.WriteString("...")
			break
		}
		if unicode.IsControl(r) || r == '\u2028' || r == '\u2029' || unicode.IsSpace(r) {
			fmt.Fprintf(&b, "\\u%04x", r)
		} else {
			b.WriteRune(r)
		}
		count++
	}
	return b.String()
}

func classifyAuthReason(errMsg string) string {
	switch errMsg {
	case "invalid server auth state", "invalid server secret":
		return "server_auth_state"
	case "missing Bearer token":
		return "missing_bearer"
	case "empty Bearer token":
		return "empty_bearer"
	case "malformed dvt1 token", "invalid dvt1 token fields", "invalid signature hex":
		return "malformed_token"
	case "token signature mismatch":
		return "bad_signature"
	case "token expired":
		return "expired_token"
	case "unauthorized token", "invalid static token hash", "static token mismatch":
		return "invalid_static"
	default:
		return "unknown"
	}
}

func classifyPath(p string) string {
	switch {
	case p == "/v1/health", p == "/v1/client", p == "/v1/artifacts",
		p == "/v1/runs", p == "/v1/write", p == "/v1/edit", p == "/v1/read":
		return p
	case p == "/v1/jobs" || strings.HasPrefix(p, "/v1/jobs/"):
		return "/v1/jobs"
	default:
		return "other"
	}
}

func forwardedClientIP(r *http.Request) string {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		host = r.RemoteAddr
	}
	ip := net.ParseIP(strings.Trim(host, "[]"))
	if ip == nil || !ip.IsLoopback() {
		return ""
	}
	raw := strings.TrimSpace(r.Header.Get("CF-Connecting-IP"))
	if raw == "" {
		xff := r.Header.Get("X-Forwarded-For")
		if idx := strings.IndexByte(xff, ','); idx >= 0 {
			xff = xff[:idx]
		}
		raw = strings.TrimSpace(xff)
	}
	if raw == "" || strings.ContainsAny(raw, "\r\n\t ") || net.ParseIP(raw) == nil {
		return ""
	}
	return raw
}

func WriteError(w http.ResponseWriter, status int, code, message string) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	resp := map[string]any{
		"ok": false,
		"error": map[string]string{
			"code":    code,
			"message": message,
		},
	}
	_ = json.NewEncoder(w).Encode(resp)
}
