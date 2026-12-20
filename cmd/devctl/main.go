package main

import (
	"fmt"
	"io"
	"os"
	"strings"
)

const topHelpText = `Usage:
  devctl [-C DIR] [-w] [-f SCRIPT] [--env K=V] [--stdin FILE|-] [--timeout SEC] [cmd | -- prog args...]
  devctl [-C DIR] [-w] << 'EOF' ... EOF
  (stdout defaults to a 16 KiB Output Cap with spill-to-file; pass --no-trunc or --max-output N to override)

Subcommands:
  status      Verify connectivity, host OS/arch, and active endpoint
  read_file   Read file slice:   devctl [-C DIR] read_file <remote_path> [--start-line N] [--end-line M] [--offset BYTES] [-N]
  write_file  Write/append file: devctl [-C DIR] write_file <remote_path> [--overwrite | --append] [--content STR | --stdin | -f FILE]
  edit_file   Edit single file:  devctl [-C DIR] edit_file <remote_path> (--target S --replacement R | -f FILE | stdin) [--all] [--dry-run]
  push        Upload file/dir:   devctl [-C DIR] push [--include-all] <local> <remote> [--mode OCTAL]
  pull        Download file/dir: devctl [-C DIR] pull [--include-all] <remote>... <local>
  job         Background jobs:   devctl job <start|list|logs|wait|cancel> [options]

Run 'devctl <subcommand> --help' for subcommand flags.`

var subHelpText = map[string]string{
	"status":     "Usage: devctl status",
	"push":       "Usage: devctl [-C DIR] push [--include-all] <local_path> <remote_path> [--mode OCTAL]\n(Directory pushes exclude .git, node_modules, __pycache__, .venv, target unless --include-all)",
	"pull":       "Usage: devctl [-C DIR] pull [--include-all] <remote_path>... <local_path>\n(Directory pulls exclude .git, node_modules, __pycache__, .venv, target unless --include-all)",
	"patch":      "Usage: devctl [-C DIR] patch [-f LOCAL_PATCH_FILE] [--dry-run]\n(Reads Codex *** Begin Patch envelope from -f or stdin; all-or-nothing atomic apply)",
	"read":       "Usage: devctl [-C DIR] read <remote_path> [--lines START:END] [-N|--no-numbers]",
	"read_file":  "Usage: devctl [-C DIR] read_file <remote_path> [--start-line N] [--end-line M] [--lines A:B] [--offset BYTES] [-N|--no-numbers]",
	"write_file": "Usage: devctl [-C DIR] write_file <remote_path> [--overwrite | --append] [--content STR | --stdin | -f FILE]",
	"edit_file":  "Usage: devctl [-C DIR] edit_file <remote_path> (--target STR --replacement STR | -f FILE | stdin SEARCH/REPLACE) [--all] [--dry-run]",
	"job":        "Usage:\n  devctl job start [--wait|-w] [-C DIR] [-f SCRIPT | --shell CMD | cmd | -- <prog> args...] [--label NAME] [--timeout SEC]\n  devctl job list\n  devctl job logs <job_id> [--follow|-f] [--timeout <sec>]\n  devctl job wait <job_id> [--timeout <sec>] [--tail <lines>]\n  devctl job cancel <job_id>",
}

type typoHint struct {
	msg      string
	multiArg bool
}

var likelySubcommandTypos = map[string]typoHint{
	"jobs":                 {msg: "job list"},
	"stat":                 {msg: "status"},
	"stats":                {msg: "status"},
	"logs":                 {msg: "job logs"},
	"cancel":               {msg: "job cancel"},
	"put":                  {msg: "push", multiArg: true},
	"get":                  {msg: "pull"},
	"view_file":            {msg: "read_file", multiArg: true},
	"write_to_file":        {msg: "write_file", multiArg: true},
	"replace_file_content": {msg: "edit_file", multiArg: true},
	"edit":                 {msg: "edit_file", multiArg: true},
	"write":                {msg: "write_file", multiArg: true},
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
		return streamRunSpec(taskSpec{Shell: string(raw)}, false)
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
	if len(argv) == 1 && (argv[0] == "--pool-stop" || argv[0] == "pool-stop") {
		return stopPoolDaemon()
	}
	if len(argv) == 1 && (argv[0] == "--version" || argv[0] == "-V") {
		fmt.Printf("devctl %s\n", clientVersion)
		return 0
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
	if sub, rest, ok := rewriteLeadingCWDSubcommand(argv); ok {
		if code, handled := dispatchNamedSubcommand(sub, rest); handled {
			return code
		}
	}
	return dispatchTopLevelTask(argv)
}

func rewriteLeadingCWDSubcommand(argv []string) (string, []string, bool) {
	dir, rest, ok := peelLeadingCWD(argv)
	if !ok || len(rest) == 0 {
		return "", nil, false
	}
	sub, tail := rest[0], rest[1:]
	switch sub {
	case "patch", "read", "read_file", "write_file", "edit_file", "push", "pull":
		return sub, append([]string{"-C", dir}, tail...), true
	case "job":
		if len(tail) > 0 && tail[0] == "start" {
			return sub, append([]string{"start", "-C", dir}, tail[1:]...), true
		}
		return sub, tail, true
	default:
		return "", nil, false
	}
}

func peelLeadingCWD(argv []string) (string, []string, bool) {
	if len(argv) == 0 {
		return "", nil, false
	}
	if (argv[0] == "-C" || argv[0] == "--cwd") && len(argv) >= 2 {
		return argv[1], argv[2:], true
	}
	if rest, ok := strings.CutPrefix(argv[0], "-C="); ok && rest != "" {
		return rest, argv[1:], true
	}
	if rest, ok := strings.CutPrefix(argv[0], "--cwd="); ok && rest != "" {
		return rest, argv[1:], true
	}
	return "", nil, false
}

var namedDispatchers = map[string]func([]string) int{
	"status":     func(_ []string) int { return cmdStatus() },
	"push":       cmdPush,
	"pull":       cmdPull,
	"job":        cmdJob,
	"patch":      cmdPatch,
	"read":       cmdRead,
	"read_file":  cmdReadFile,
	"write_file": cmdWriteFile,
	"edit_file":  cmdEditFile,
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

func unwrapLegacyExec(argv []string) ([]string, bool) {
	if len(argv) > 1 && argv[0] == "exec" {
		return argv[1:], true
	}
	return argv, false
}

func dispatchTopLevelTask(argv []string) int {
	argv, legacyExec := unwrapLegacyExec(argv)
	cleanArgs, wait := extractJobStartWait(argv)
	checkArgs := cleanArgs
	for {
		_, rest, ok := peelLeadingCWD(checkArgs)
		if !ok {
			break
		}
		checkArgs = rest
	}
	if len(checkArgs) >= 1 && !strings.HasPrefix(checkArgs[0], "-") {
		if hint, isTypo := likelySubcommandTypos[checkArgs[0]]; isTypo && (len(checkArgs) == 1 || hint.multiArg) {
			fmt.Fprintf(os.Stderr, "devctl: unknown subcommand %q (did you mean 'devctl %s'?)\n", checkArgs[0], hint.msg)
			return 2
		}
	}
	spec, err := parseTaskWithStdinFallback(cleanArgs, true, true)
	if err != nil {
		fmt.Fprintf(os.Stderr, "devctl: %v (run 'devctl --help')\n", err)
		return 2
	}
	if wait {
		return startJobFromSpec(spec, true)
	}
	return streamRunSpec(spec, legacyExec)
}
