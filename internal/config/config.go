package config

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"runtime"
)

const DefaultListen = "127.0.0.1:19443"

type Config struct {
	Listen            string   `json:"listen"`
	HMACSecretHex     string   `json:"hmac_secret_hex"`
	StaticTokenSHA256 string   `json:"static_token_sha256,omitempty"`
	AllowedRoots      []string `json:"allowed_roots"`
}

func DefaultPath() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", fmt.Errorf("resolve home directory: %w", err)
	}
	return filepath.Join(home, ".config", "devd", "config.json"), nil
}

func GenerateSecretHex() (string, error) {
	buf := make([]byte, 32)
	if _, err := rand.Read(buf); err != nil {
		return "", fmt.Errorf("generate random secret: %w", err)
	}
	return hex.EncodeToString(buf), nil
}

func Init(path string) (*Config, error) {
	secretHex, err := GenerateSecretHex()
	if err != nil {
		return nil, err
	}
	home, err := os.UserHomeDir()
	if err != nil {
		home = os.TempDir()
	}
	cfg := &Config{
		Listen:        DefaultListen,
		HMACSecretHex: secretHex,
		AllowedRoots:  []string{home, os.TempDir()},
	}
	if err := Save(path, cfg); err != nil {
		return nil, err
	}
	return cfg, nil
}

func Save(path string, cfg *Config) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return fmt.Errorf("create config dir: %w", err)
	}
	data, err := json.MarshalIndent(cfg, "", "  ")
	if err != nil {
		return fmt.Errorf("marshal config: %w", err)
	}
	data = append(data, '\n')
	tmp := path + ".tmp"
	if err := os.WriteFile(tmp, data, 0o600); err != nil {
		return fmt.Errorf("write temp config: %w", err)
	}
	if err := os.Chmod(tmp, 0o600); err != nil {
		_ = os.Remove(tmp)
		return fmt.Errorf("chmod temp config: %w", err)
	}
	if err := os.Rename(tmp, path); err != nil {
		_ = os.Remove(tmp)
		return fmt.Errorf("rename config: %w", err)
	}
	return nil
}

func Load(path string, allowNonLoopback bool) (*Config, error) {
	info, err := os.Stat(path)
	if err != nil {
		return nil, fmt.Errorf("stat config %s: %w", path, err)
	}
	if runtime.GOOS != "windows" && info.Mode().Perm()&0o077 != 0 {
		return nil, fmt.Errorf("config %s permissions %04o are too open; must be 0600", path, info.Mode().Perm())
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read config %s: %w", path, err)
	}
	var cfg Config
	if err := json.Unmarshal(raw, &cfg); err != nil {
		return nil, fmt.Errorf("parse config %s: %w", path, err)
	}
	if err := Validate(&cfg, allowNonLoopback); err != nil {
		return nil, err
	}
	return &cfg, nil
}

func Validate(cfg *Config, allowNonLoopback bool) error {
	secretBytes, err := hex.DecodeString(cfg.HMACSecretHex)
	if err != nil || len(secretBytes) != 32 {
		return errors.New("hmac_secret_hex must be 64 hex characters (32 bytes)")
	}
	if len(cfg.AllowedRoots) == 0 {
		return errors.New("allowed_roots must not be empty")
	}
	return validateListenAddr(cfg.Listen, allowNonLoopback)
}

func validateListenAddr(addr string, allowNonLoopback bool) error {
	host, _, err := net.SplitHostPort(addr)
	if err != nil {
		return fmt.Errorf("invalid listen address %q: %w", addr, err)
	}
	if allowNonLoopback || host == "localhost" {
		return nil
	}
	ip := net.ParseIP(host)
	if ip == nil || !ip.IsLoopback() {
		return fmt.Errorf("refusing non-loopback listen address %q without --allow-non-loopback", addr)
	}
	return nil
}
