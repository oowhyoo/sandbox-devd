package main

import (
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"strconv"
	"strings"
	"time"

	"devd/internal/audit"
)

func parseAuditSince(raw string) (time.Duration, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return 0, nil
	}
	if strings.HasSuffix(raw, "d") {
		days, err := strconv.Atoi(strings.TrimSuffix(raw, "d"))
		if err != nil || days <= 0 {
			return 0, fmt.Errorf("invalid --since duration %q", raw)
		}
		return time.Duration(days) * 24 * time.Hour, nil
	}
	d, err := time.ParseDuration(raw)
	if err != nil || d <= 0 {
		return 0, fmt.Errorf("invalid --since duration %q", raw)
	}
	return d, nil
}

func runAudit(args []string) error {
	fs := flag.NewFlagSet("audit", flag.ContinueOnError)
	logPath := fs.String("log", audit.DefaultLogPath(), "path to audit.jsonl")
	sinceRaw := fs.String("since", "", "lookback duration (e.g. 24h, 7d)")
	gautoPath := fs.String("join-gauto", "", "optional gemini-auto events.jsonl path")
	shimsDir := fs.String("shims-dir", "", "optional directory of host shims")
	asJSON := fs.Bool("json", false, "emit JSON output")
	if err := fs.Parse(args); err != nil {
		return err
	}
	since, err := parseAuditSince(*sinceRaw)
	if err != nil {
		return err
	}
	rep, err := audit.Analyze(audit.AnalyzeOptions{
		LogPath:   *logPath,
		Since:     since,
		GautoPath: *gautoPath,
		ShimsDir:  *shimsDir,
	})
	if err != nil {
		return err
	}
	if *asJSON {
		enc := json.NewEncoder(os.Stdout)
		enc.SetIndent("", "  ")
		return enc.Encode(rep)
	}
	fmt.Print(audit.FormatReportText(rep))
	return nil
}
