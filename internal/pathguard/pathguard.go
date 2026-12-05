package pathguard

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

var (
	ErrOutsideRoot   = errors.New("path is outside allowed workspace roots")
	ErrProtectedPath = errors.New("path is protected by devd self-defense policy")
)

func outsideRootErr(rawPath string) error {
	return fmt.Errorf("%w: %q (hint: use home-relative path like 'projects/app' or single-quote '~/...')", ErrOutsideRoot, rawPath)
}

type Guard struct {
	homeDir        string
	allowedRoots   []string
	noReadPrefixes []string
	noWriteExact   []string
}

func New(homeDir string, allowedRoots []string) (*Guard, error) {
	if homeDir == "" {
		var err error
		homeDir, err = os.UserHomeDir()
		if err != nil {
			return nil, fmt.Errorf("resolve home: %w", err)
		}
	}
	realHome, err := resolveCanonical(homeDir)
	if err != nil {
		return nil, fmt.Errorf("canonicalize home %s: %w", homeDir, err)
	}
	var roots []string
	for _, r := range allowedRoots {
		expanded := expandHome(r, realHome)
		canon, err := resolveCanonical(expanded)
		if err != nil {
			continue
		}
		roots = append(roots, canon)
	}
	if len(roots) == 0 {
		return nil, errors.New("no valid allowed_roots")
	}
	cfgDir := filepath.Join(realHome, ".config", "devd")
	return &Guard{
		homeDir:        realHome,
		allowedRoots:   roots,
		noReadPrefixes: []string{cfgDir},
		noWriteExact: []string{
			cfgDir,
			filepath.Join(realHome, ".local", "bin", "devd"),
			filepath.Join(realHome, ".config", "systemd", "user", "devd.service"),
		},
	}, nil
}

func (g *Guard) HomeDir() string {
	return g.homeDir
}

func (g *Guard) ResolveRead(rawPath string) (string, error) {
	canon, err := g.resolveInRoots(rawPath)
	if err != nil {
		return "", err
	}
	for _, p := range g.noReadPrefixes {
		if hasPathPrefix(canon, p) {
			return "", ErrProtectedPath
		}
	}
	return canon, nil
}

func (g *Guard) ResolveWrite(rawPath string) (string, error) {
	canon, err := g.resolveInRoots(rawPath)
	if err != nil {
		return "", err
	}
	for _, p := range g.noWriteExact {
		if hasPathPrefix(canon, p) {
			return "", ErrProtectedPath
		}
	}
	return canon, nil
}

func (g *Guard) ResolveWithinTarget(baseCanon, relEntry string) (string, error) {
	if filepath.IsAbs(relEntry) {
		return "", outsideRootErr(relEntry)
	}
	cleanRel := filepath.Clean(relEntry)
	if cleanRel == ".." || strings.HasPrefix(cleanRel, ".."+string(filepath.Separator)) {
		return "", outsideRootErr(relEntry)
	}
	joined := filepath.Join(baseCanon, cleanRel)
	canon, err := g.ResolveWrite(joined)
	if err != nil {
		return "", err
	}
	if !hasPathPrefix(canon, baseCanon) {
		return "", outsideRootErr(relEntry)
	}
	return canon, nil
}

func (g *Guard) resolveInRoots(rawPath string) (string, error) {
	trimmed := strings.TrimSpace(rawPath)
	if trimmed == "" {
		return "", outsideRootErr(rawPath)
	}
	expanded := expandHome(trimmed, g.homeDir)
	if !filepath.IsAbs(expanded) {
		expanded = filepath.Join(g.homeDir, expanded)
	}
	canon, err := resolveCanonical(expanded)
	if err != nil {
		return "", err
	}
	for _, root := range g.allowedRoots {
		if hasPathPrefix(canon, root) {
			return canon, nil
		}
	}
	return "", outsideRootErr(rawPath)
}

func expandHome(p, home string) string {
	if p == "~" {
		return home
	}
	if strings.HasPrefix(p, "~/") {
		return filepath.Join(home, p[2:])
	}
	return p
}

func resolveCanonical(absPath string) (string, error) {
	cleaned := filepath.Clean(absPath)
	cur := cleaned
	var missing []string
	for {
		realCur, err := filepath.EvalSymlinks(cur)
		if err == nil {
			for i := len(missing) - 1; i >= 0; i-- {
				realCur = filepath.Join(realCur, missing[i])
			}
			return filepath.Clean(realCur), nil
		}
		if !errors.Is(err, os.ErrNotExist) {
			return "", err
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			return cleaned, nil
		}
		missing = append(missing, filepath.Base(cur))
		cur = parent
	}
}

func hasPathPrefix(target, prefix string) bool {
	if prefix == "/" {
		return strings.HasPrefix(target, "/")
	}
	return target == prefix || strings.HasPrefix(target, prefix+string(filepath.Separator))
}
