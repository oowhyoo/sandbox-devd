package main

import (
	"bytes"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
)

var (
	reSkillRev  = regexp.MustCompile(`<!-- skill-rev: v[0-9]+\.[0-9]+\.[0-9]+ -->`)
	rePrivateID = regexp.MustCompile(`(?:\b10\.\d{1,3}\.\d{1,3}\.\d{1,3}\b|\b192\.168\.\d{1,3}\.\d{1,3}\b|\b172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}\b|\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b)`)
)

func runRepoChecks() []string {
	var errs []string
	errs = append(errs, checkAgentsDoc()...)
	errs = append(errs, checkLegacyRuleFiles()...)
	errs = append(errs, checkTrackedSecrets()...)
	errs = append(errs, checkGofmtClean()...)
	errs = append(errs, checkSkillKit()...)
	return errs
}

func checkAgentsDoc() []string {
	raw, err := os.ReadFile("AGENTS.md")
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return []string{fmt.Sprintf("AGENTS.md: %v", err)}
	}
	var errs []string
	s := string(raw)
	if lines := strings.Count(s, "\n") + 1; lines > 200 {
		errs = append(errs, fmt.Sprintf("AGENTS.md is %d lines (hard gate 200)", lines))
	}
	if hasHiddenUnicode(s) {
		errs = append(errs, "Hidden zero-width/bidirectional Unicode detected in AGENTS.md")
	}
	return errs
}

func hasHiddenUnicode(s string) bool {
	for _, r := range s {
		if (r >= 0x200b && r <= 0x200f) || (r >= 0x202a && r <= 0x202e) || (r >= 0x2060 && r <= 0x206f) || r == 0xfeff {
			return true
		}
	}
	return false
}

func checkLegacyRuleFiles() []string {
	var errs []string
	for _, name := range []string{".cursorrules", ".windsurfrules"} {
		if _, err := os.Stat(name); err == nil {
			errs = append(errs, fmt.Sprintf("Legacy %s detected; merge into AGENTS.md and remove", name))
		}
	}
	return errs
}

func checkTrackedSecrets() []string {
	if exec.Command("git", "rev-parse", "--is-inside-work-tree").Run() != nil {
		return nil
	}
	out, err := exec.Command("git", "ls-files", ".env", ".env.*", "*.pem", "*.key", "config.local.json", ":!.env.example").Output()
	if err != nil {
		return nil
	}
	if s := strings.TrimSpace(string(out)); s != "" {
		return []string{fmt.Sprintf("Secret file tracked in git: %s", s)}
	}
	return nil
}

func checkGofmtClean() []string {
	out, err := exec.Command("gofmt", "-l", ".").Output()
	if err != nil {
		return []string{fmt.Sprintf("gofmt check failed: %v", err)}
	}
	if s := strings.TrimSpace(string(bytes.TrimSpace(out))); s != "" {
		return []string{fmt.Sprintf("Unformatted Go files (run gofmt -w .): %s", strings.ReplaceAll(s, "\n", ", "))}
	}
	return nil
}

func checkSkillKit() []string {
	raw, err := os.ReadFile(filepath.Join("skill", "SKILL.md"))
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return []string{fmt.Sprintf("skill/SKILL.md: %v", err)}
	}
	var errs []string
	s := string(raw)
	if lines := strings.Count(s, "\n") + 1; lines > 45 {
		errs = append(errs, fmt.Sprintf("skill/SKILL.md is %d lines (hard cap 45)", lines))
	}
	if !reSkillRev.MatchString(s) {
		errs = append(errs, "skill/SKILL.md missing <!-- skill-rev: vX.Y.Z --> marker")
	}
	errs = append(errs, scanSkillPrivateRefs("skill")...)
	return errs
}

func scanSkillPrivateRefs(root string) []string {
	var errs []string
	_ = filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if err != nil || d.IsDir() {
			return nil
		}
		if !strings.HasSuffix(path, ".md") && !strings.HasSuffix(path, ".tmpl") {
			return nil
		}
		b, rerr := os.ReadFile(path)
		if rerr != nil {
			return nil
		}
		text := string(b)
		if m := rePrivateID.FindString(text); m != "" {
			errs = append(errs, fmt.Sprintf("%s: contains private/personal reference %q", path, m))
		}
		if extra := strings.TrimSpace(os.Getenv("HARNESS_EXTRA_PRIVATE_REGEX")); extra != "" {
			if reExtra, cerr := regexp.Compile(extra); cerr == nil {
				if m := reExtra.FindString(text); m != "" {
					errs = append(errs, fmt.Sprintf("%s: contains private/personal reference %q", path, m))
				}
			}
		}
		return nil
	})
	return errs
}
