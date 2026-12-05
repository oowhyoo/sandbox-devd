package main

import (
	"fmt"
	"io"
	"os"
	"strings"
)

const topHelpText = `Usage: devctl <subcommand> [options]

Subcommands:
  status        Verify connectivity, server version, and active endpoint
  ls            List directory:    devctl ls [remote_path...]
  cat           Read text file:    devctl cat <remote_path...>
  df            Check disk usage:  devctl df [remote_path...]
  du            Directory sizes:   devctl du [remote_path...]
  exec          Run argv directly: devctl exec [-C DIR] [--env K=V] [--stdin FILE|-] -- <prog> [args...]
  run           Run script/cmd:    devctl run [-C DIR] [-f SCRIPT] [--env K=V] [--timeout SEC] [cmd]
  push          Upload file/dir:   devctl push <local> <remote> [--mode OCTAL]
  pull          Download file/dir: devctl pull [--include-all] <remote>... <local>
  sync          Incremental sync:  devctl sync <local_dir> <remote_dir> [--delete] [--force] [--exclude PAT]
  job           Background jobs:   devctl job <start|list|logs|cancel> [options]
  install-sdk   Install devx Python module into user site-packages
  pool-stop     Stop local connection multiplexer daemon

Run 'devctl <subcommand> --help' for subcommand flags.`

var subHelpText = map[string]string{
	"status":      "Usage: devctl status",
	"ls":          "Usage: devctl ls [remote_path...]",
	"cat":         "Usage: devctl cat <remote_path...>",
	"df":          "Usage: devctl df [remote_path...]",
	"du":          "Usage: devctl du [remote_path...]",
	"pool-stop":   "Usage: devctl pool-stop",
	"install-sdk": "Usage: devctl install-sdk [--target-dir DIR]",
	"exec":        "Usage: devctl exec [-C|--cwd DIR] [--env KEY=VAL] [--stdin FILE|-] [--timeout SEC] -- <prog> [args...]",
	"run":         "Usage: devctl run [-C|--cwd DIR] [-f|--file SCRIPT] [--env KEY=VAL] [--stdin FILE|-] [--timeout SEC] [shell_cmd]",
	"push":        "Usage: devctl push <local_path> <remote_path> [--mode OCTAL]",
	"pull":        "Usage: devctl pull [--include-all] <remote_path>... <local_path>\n(Directory pulls exclude .git, node_modules, __pycache__, .venv, target unless --include-all)",
	"sync":        "Usage: devctl sync <local_dir> <remote_dir> [--delete] [--force] [--exclude PATTERN]...\n(--delete removes remote files deleted locally since last pull/sync; --force overwrites remote edits)",
	"job":         "Usage:\n  devctl job start [-C DIR] [-f SCRIPT | --shell CMD | -- <prog> args...] [--label NAME] [--timeout SEC]\n  devctl job list\n  devctl job logs <job_id> [--follow|-f]\n  devctl job cancel <job_id>",
}

var likelySubcommandTypos = map[string]string{
	"jobs":   "job list",
	"runs":   "run",
	"stat":   "status",
	"stats":  "status",
	"logs":   "job logs",
	"cancel": "job cancel",
	"stop":   "pool-stop",
}

func stdinIsTTY() bool {
	info, err := os.Stdin.Stat()
	if err != nil {
		return true
	}
	return (info.Mode() & os.ModeCharDevice) != 0
}

func hasHelpFlag(args []string) bool {
	for _, a := range args {
		if a == "--" {
			return false
		}
		if a == "-h" || a == "--help" {
			return true
		}
	}
	return false
}

func isHelpToken(tok string) bool {
	return tok == "-h" || tok == "--help" || tok == "help"
}

func printRequestedHelp(rest []string) int {
	if len(rest) > 0 {
		if h, ok := subHelpText[rest[0]]; ok {
			fmt.Println(h)
			return 0
		}
	}
	fmt.Println(topHelpText)
	return 0
}

func runStdinOrHelp() int {
	if stdinIsTTY() {
		fmt.Println(topHelpText)
		return 0
	}
	raw, err := io.ReadAll(os.Stdin)
	if err == nil && strings.TrimSpace(string(raw)) != "" {
		return streamRunSpec(taskSpec{Shell: string(raw)})
	}
	return 0
}

func main() {
	os.Exit(dispatchMain(os.Args[1:]))
}

func dispatchMain(argv []string) int {
	if len(argv) == 1 && argv[0] == "--pool-daemon" {
		return runPoolDaemon()
	}
	if len(argv) == 0 {
		return runStdinOrHelp()
	}
	if isHelpToken(argv[0]) {
		return printRequestedHelp(argv[1:])
	}
	if code, handled := dispatchNamedSubcommand(argv[0], argv[1:]); handled {
		return code
	}
	return dispatchTopLevelFallback(argv)
}

var namedDispatchers = map[string]func([]string) int{
	"status":      func(_ []string) int { return cmdStatus() },
	"ls":          cmdLS,
	"cat":         cmdCat,
	"df":          cmdDF,
	"du":          cmdDU,
	"pool-stop":   func(_ []string) int { return stopPoolDaemon() },
	"install-sdk": cmdInstallSDK,
	"exec":        cmdExec,
	"run":         cmdRun,
	"push":        cmdPush,
	"pull":        cmdPull,
	"sync":        cmdSync,
	"job":         cmdJob,
}

func dispatchNamedSubcommand(sub string, rest []string) (int, bool) {
	fn, ok := namedDispatchers[sub]
	if !ok {
		return 0, false
	}
	if hasHelpFlag(rest) {
		fmt.Println(subHelpText[sub])
		return 0, true
	}
	return fn(rest), true
}

func dispatchTopLevelFallback(argv []string) int {
	first := argv[0]
	if strings.HasPrefix(first, "-") {
		if isTopLevelRunFlag(first) {
			return cmdRun(argv)
		}
		fmt.Fprintf(os.Stderr, "devctl: unknown option %q (run 'devctl --help')\n", first)
		return 2
	}
	if len(argv) == 1 {
		if hint, isTypo := likelySubcommandTypos[first]; isTypo {
			fmt.Fprintf(os.Stderr, "devctl: unknown subcommand %q (did you mean 'devctl %s'?)\n", first, hint)
			return 2
		}
	}
	return streamRunSpec(taskSpec{Shell: strings.Join(argv, " ")})
}

func isTopLevelRunFlag(tok string) bool {
	key := tok
	if eq := strings.IndexByte(tok, '='); eq >= 0 {
		key = tok[:eq]
	}
	return key == "-C" || key == "--cwd" || key == "-f" || key == "--file"
}
