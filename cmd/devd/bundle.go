package main

import (
	"archive/tar"
	"compress/gzip"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"devd/internal/clientembed"
	"devd/internal/config"
)

const bundleInstallPy = `#!/usr/bin/env python3
import os, shutil, subprocess, sys

here = os.path.dirname(os.path.abspath(__file__))
ext = ".exe" if os.name == "nt" else ""
share_dir = os.path.expanduser("~/.local/share/devctl")
bin_dir = os.path.expanduser("~/.local/bin")
cfg_dir = os.path.expanduser("~/.config/devctl")
os.makedirs(share_dir, mode=0o700, exist_ok=True)
os.makedirs(bin_dir, exist_ok=True)
os.makedirs(cfg_dir, mode=0o700, exist_ok=True)

src_bin = os.path.join(here, "devctl" + ext)
if not os.path.exists(src_bin):
    src_bin = os.path.join(here, "devctl")
engine_dst = os.path.join(share_dir, "devctld" + ext)
cli_dst = os.path.join(bin_dir, "devctl" + ext)
shutil.copy2(src_bin, engine_dst)
shutil.copy2(src_bin, cli_dst)
if os.name != "nt":
    os.chmod(cfg_dir, 0o700)
    os.chmod(engine_dst, 0o700)
    os.chmod(cli_dst, 0o700)
    sys_bin_dir = os.environ.get("DEVCTL_SYSTEM_BIN_DIR", "/usr/local/bin").strip()
    if sys_bin_dir and os.path.abspath(sys_bin_dir) != os.path.abspath(bin_dir) and os.access(sys_bin_dir, os.W_OK):
        sys_dst = os.path.join(sys_bin_dir, "devctl")
        try:
            if os.path.lexists(sys_dst):
                os.unlink(sys_dst)
            os.symlink(cli_dst, sys_dst)
        except OSError:
            shutil.copy2(src_bin, sys_dst)
            os.chmod(sys_dst, 0o755)
shutil.copy2(os.path.join(here, "config.json"), os.path.join(cfg_dir, "config.json"))
if os.name != "nt":
    os.chmod(os.path.join(cfg_dir, "config.json"), 0o600)

res = subprocess.run([engine_dst, "status"])
sys.exit(res.returncode)
`

type bundleSpec struct {
	outPath      string
	binPath      string
	binEntryName string
	baseURL      string
	fallbackURLs []string
	token        string
}

func sha256Hex(s string) string {
	sum := sha256.Sum256([]byte(s))
	return hex.EncodeToString(sum[:])
}

func tokenMatchesHash(tok, wantHash string) bool {
	tok = strings.TrimSpace(tok)
	wantHash = strings.ToLower(strings.TrimSpace(wantHash))
	if tok == "" || wantHash == "" {
		return false
	}
	got := sha256Hex(tok)
	return subtle.ConstantTimeCompare([]byte(got), []byte(wantHash)) == 1
}

func mintAndPersistStaticKey(cfgPath string, cfg *config.Config) (string, error) {
	if cfg == nil {
		loaded, err := config.Load(cfgPath, true)
		if err != nil {
			return "", err
		}
		cfg = loaded
	}
	rawHex, err := config.GenerateSecretHex()
	if err != nil {
		return "", err
	}
	key := "dvk1_" + rawHex
	cfg.StaticTokenSHA256 = sha256Hex(key)
	if err := config.Save(cfgPath, cfg); err != nil {
		return "", err
	}
	return key, nil
}

func resolveBundleToken(cfgPath, outPath, explicitToken string, rotate bool) (string, error) {
	tok := strings.TrimSpace(explicitToken)
	if tok != "" {
		if rotate {
			return "", errors.New("cannot combine --token with --rotate")
		}
		return tok, nil
	}
	cfg, err := config.Load(cfgPath, true)
	if err != nil {
		return "", err
	}
	wantHash := strings.TrimSpace(cfg.StaticTokenSHA256)
	if rotate || wantHash == "" {
		return mintAndPersistStaticKey(cfgPath, cfg)
	}
	if reused, ok := findMatchingStaticToken(wantHash, outPath); ok {
		return reused, nil
	}
	return "", fmt.Errorf("existing static token hash in %s cannot be recovered; pass --token <tok> to reuse it or --rotate to mint a new key", cfgPath)
}

func findMatchingStaticToken(wantHash, outPath string) (string, bool) {
	if tok := readTokenFromBundleArchive(outPath); tokenMatchesHash(tok, wantHash) {
		return tok, true
	}
	if tok := readTokenFromClientConfig(defaultClientConfigPath()); tokenMatchesHash(tok, wantHash) {
		return tok, true
	}
	if tok := readTokenFromBundleArchive(defaultRecoveryBundlePath()); tokenMatchesHash(tok, wantHash) {
		return tok, true
	}
	return "", false
}

func defaultClientConfigPath() string {
	if p := strings.TrimSpace(os.Getenv("DEVCTL_CONFIG")); p != "" {
		return p
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	return filepath.Join(home, ".config", "devctl", "config.json")
}

func defaultRecoveryBundlePath() string {
	if p := strings.TrimSpace(os.Getenv("DEVD_RECOVERY_BUNDLE")); p != "" {
		return p
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	return filepath.Join(home, "backups", "devd", "devctl-sandbox-bundle.tar.gz")
}

func readTokenFromClientConfig(path string) string {
	if strings.TrimSpace(path) == "" {
		return ""
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return ""
	}
	var doc struct {
		Token string `json:"token"`
	}
	if err := json.Unmarshal(raw, &doc); err != nil {
		return ""
	}
	return strings.TrimSpace(doc.Token)
}

func readTokenFromBundleArchive(path string) string {
	if strings.TrimSpace(path) == "" {
		return ""
	}
	f, err := os.Open(path)
	if err != nil {
		return ""
	}
	defer f.Close()
	gzr, err := gzip.NewReader(f)
	if err != nil {
		return ""
	}
	defer gzr.Close()
	tr := tar.NewReader(gzr)
	for {
		hdr, err := tr.Next()
		if err != nil {
			return ""
		}
		if strings.TrimPrefix(hdr.Name, "./") != "devctl-bundle/config.json" {
			continue
		}
		raw, err := io.ReadAll(io.LimitReader(tr, 1<<20))
		if err != nil {
			return ""
		}
		var doc struct {
			Token string `json:"token"`
		}
		if err := json.Unmarshal(raw, &doc); err != nil {
			return ""
		}
		return strings.TrimSpace(doc.Token)
	}
}

func parseCSVURLs(raw string) []string {
	out := []string{}
	for _, part := range strings.Split(raw, ",") {
		u := strings.TrimRight(strings.TrimSpace(part), "/")
		if u != "" {
			out = append(out, u)
		}
	}
	return out
}

func defaultBundleArch() string {
	if runtime.GOOS == "windows" {
		return "amd64"
	}
	return runtime.GOARCH
}

func runBundle(args []string) error {
	fs := flag.NewFlagSet("bundle", flag.ContinueOnError)
	cfgFlag := fs.String("config", "", "path to server config.json")
	baseURL := fs.String("base-url", "", "public devd base URL")
	fallbacks := fs.String("fallback-urls", "", "comma-separated fallback devd URLs")
	clientOS := fs.String("client-os", "linux", "target client OS for bundled devctl")
	clientArch := fs.String("client-arch", defaultBundleArch(), "target client arch for bundled devctl")
	outPath := fs.String("out", "", "output .tar.gz bundle path")
	tokFlag := fs.String("token", "", "optional pre-issued token")
	rotateFlag := fs.Bool("rotate", false, "rotate and persist a new static token in server config.json")
	if err := fs.Parse(args); err != nil {
		return err
	}
	if strings.TrimSpace(*baseURL) == "" || strings.TrimSpace(*outPath) == "" {
		return errors.New("usage: devd bundle --base-url <url> --out <bundle.tar.gz> [--fallback-urls <u1,u2>] [--client-os linux] [--client-arch amd64] [--config <path>] [--token <tok>] [--rotate]")
	}
	cfgPath, err := resolveConfigPath(*cfgFlag)
	if err != nil {
		return err
	}
	binPath, _, _, err := clientembed.ClientSHA256ForTarget(*clientOS, *clientArch)
	if err != nil {
		return err
	}
	tok, err := resolveBundleToken(cfgPath, *outPath, *tokFlag, *rotateFlag)
	if err != nil {
		return err
	}
	entryName := "devctl-bundle/devctl"
	if strings.EqualFold(strings.TrimSpace(*clientOS), "windows") {
		entryName = "devctl-bundle/devctl.exe"
	}
	spec := bundleSpec{
		outPath:      *outPath,
		binPath:      binPath,
		binEntryName: entryName,
		baseURL:      strings.TrimRight(strings.TrimSpace(*baseURL), "/"),
		fallbackURLs: parseCSVURLs(*fallbacks),
		token:        tok,
	}
	if err := writeRecoveryBundle(spec); err != nil {
		return err
	}
	fmt.Printf("wrote bundle %s\n", *outPath)
	return nil
}

func writeRecoveryBundle(spec bundleSpec) error {
	if err := os.MkdirAll(filepath.Dir(spec.outPath), 0o700); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(filepath.Dir(spec.outPath), ".devd-bundle-*.tar.gz")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	ok := false
	defer func() {
		_ = tmp.Close()
		if !ok {
			_ = os.Remove(tmpName)
		}
	}()
	if err := buildBundleArchive(tmp, spec); err != nil {
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Chmod(tmpName, 0o600); err != nil {
		return err
	}
	if err := os.Rename(tmpName, spec.outPath); err != nil {
		return err
	}
	ok = true
	return nil
}

func buildBundleArchive(dst io.Writer, spec bundleSpec) error {
	gzw, _ := gzip.NewWriterLevel(dst, 6)
	defer gzw.Close()
	tw := tar.NewWriter(gzw)
	defer tw.Close()
	now := time.Now()

	cfgBytes, _ := json.MarshalIndent(map[string]any{
		"base_url":      spec.baseURL,
		"fallback_urls": spec.fallbackURLs,
		"token":         spec.token,
	}, "", "  ")
	cfgBytes = append(cfgBytes, '\n')

	if err := addTarBytes(tw, "devctl-bundle/config.json", cfgBytes, 0o600, now); err != nil {
		return err
	}
	if err := addTarBytes(tw, "devctl-bundle/install.py", []byte(bundleInstallPy), 0o700, now); err != nil {
		return err
	}
	return addTarFileFromDisk(tw, spec.binEntryName, spec.binPath, 0o700, now)
}

func addTarBytes(tw *tar.Writer, name string, data []byte, mode int64, modTime time.Time) error {
	hdr := &tar.Header{Name: name, Mode: mode, Size: int64(len(data)), ModTime: modTime}
	if err := tw.WriteHeader(hdr); err != nil {
		return err
	}
	_, err := tw.Write(data)
	return err
}

func addTarFileFromDisk(tw *tar.Writer, name, srcPath string, mode int64, modTime time.Time) error {
	f, err := os.Open(srcPath)
	if err != nil {
		return err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return err
	}
	hdr := &tar.Header{Name: name, Mode: mode, Size: info.Size(), ModTime: modTime}
	if err := tw.WriteHeader(hdr); err != nil {
		return err
	}
	_, err = io.Copy(tw, f)
	return err
}
