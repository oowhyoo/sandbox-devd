"""Self-guiding CLI argparse errors and machine-readable capability manifests."""

import argparse
import difflib
import json
import re
import sys

GTASK_CMD_ALIASES = {
    "status": "Use `gtask snapshot` for full state, or `gtask ls` for active sessions.",
    "tabs": "Use `gtask snapshot` for all tabs+state, or `gauto tabs [sandbox]` for tabs only.",
    "list": "Use `gtask ls` to list task sessions, or `gtask accounts` for sandboxes.",
    "ps": "Use `gtask ls` to list active task sessions, or `gtask snapshot` for full state.",
    "delete": "Use `gtask rm <task_id>` to release a task session lease.",
    "remove": "Use `gtask rm <task_id>` to release a task session lease.",
    "snap": "Use `gtask snapshot` (or `gtask snapshot --json`).",
    "overview": "Use `gtask snapshot` for a single-call full system overview.",
    "state": "Use `gtask snapshot` for a single-call full system overview.",
    "caps": "Use `gtask capabilities --json` for the machine-readable command manifest.",
    "manifest": "Use `gtask capabilities --json` for the machine-readable command manifest.",
    "schema": "Use `gtask capabilities --json` for the machine-readable command manifest.",
    "b": "Use `gtask board` (or `gtask board --json`) for the project-grouped status board.",
    "dashboard": "Use `gtask board` (or `gtask board --json`) for the project-grouped status board.",
    "help": "Use `gtask --help` or `gtask capabilities --json`.",
}

GAUTO_CMD_ALIASES = {
    "ls": "Use `gauto account ls` to list sandboxes, or `gauto status` for overview.",
    "list": "Use `gauto account ls` or `gauto tabs`.",
    "tab": "Use `gauto tabs [sandbox]` to list live browser tabs.",
    "snapshot": "Use `gauto status` / `gauto tabs`, or `gtask snapshot` for full control-plane state.",
    "kill": "Use `gauto stop --down [-a <name>]` (prefer --down over --kill).",
    "caps": "Use `gauto capabilities --json` for the machine-readable command manifest.",
    "manifest": "Use `gauto capabilities --json` for the machine-readable command manifest.",
    "schema": "Use `gauto capabilities --json` for the machine-readable command manifest.",
    "accounts": "Use `gauto account ls` to list registered Account Sandboxes.",
    "help": "Use `gauto --help` or `gauto capabilities --json`.",
}

NESTED_CMD_ALIASES = {
    ("gtask", "mission"): {
        "ls": "Use `gtask mission ls` (or `gtask mission status`).",
        "list": "Use `gtask mission list` (or `gtask mission ls`).",
        "complete": "Use `gtask mission done <ID> --notes \"...\"`.",
        "finish": "Use `gtask mission done <ID> --notes \"...\"`.",
        "close": "Use `gtask mission done <ID> --notes \"...\"`.",
        "create": "Use `gtask mission add --id <ID> --title \"...\" --repo <path>`.",
        "new": "Use `gtask mission add --id <ID> --title \"...\" --repo <path>`.",
        "rm": "Use `gtask mission done <ID> --notes \"...\"` to archive a completed mission.",
        "archive": "Use `gtask mission compact` to archive DONE missions.",
    },
    ("gtask", "dispatch"): {
        "tick": "Use `gtask dispatch once` (or `gtask mission tick`).",
        "ls": "Use `gtask dispatch status` or `gtask mission ls`.",
        "list": "Use `gtask dispatch status` or `gtask mission ls`.",
    },
    ("gtask", "quota"): {
        "ls": "Use `gtask quota status` (or `gtask quota --refresh`).",
        "list": "Use `gtask quota status` (or `gtask quota --refresh`).",
    },
    ("gtask", "epic"): {
        "list": "Use `gtask epic ls` to list all registered Epics.",
        "new": "Use `gtask epic add --id <ID> --title \"...\" --repo <path> --goal \"...\"`.",
        "create": "Use `gtask epic add --id <ID> --title \"...\" --repo <path> --goal \"...\"`.",
        "show": "Use `gtask epic status <ID>` to inspect an Epic and its child DAG.",
    },
}

COMMON_FLAG_ALIASES = {
    "--sandbox": "-a / --account",
    "--acct": "-a / --account",
    "--format": "--json",
    "--output": "--json",
    "--verbose": "--full (on `gtask read`) or --json",
    "--limit": "-n / --lines",
    "--tail": "-n / --lines",
    "--refresh": "--refresh-usage (on `gtask snapshot`) or --refresh (on `gtask quota`)",
    "--kill": "--down (preferred over --kill on `gauto stop`)",
}

_INVALID_CHOICE_RE = re.compile(r"invalid choice:\s*'([^']+)'")
_UNRECOGNIZED_RE = re.compile(r"unrecognized arguments:\s*(.+)$")


def _extract_subparser_choices(parser: argparse.ArgumentParser) -> list:
    for action in getattr(parser, "_actions", []):
        if isinstance(action, argparse._SubParsersAction):
            return sorted(action.choices.keys())
    return []


def _extract_option_strings(parser: argparse.ArgumentParser) -> list:
    opts = []
    for action in getattr(parser, "_actions", []):
        for opt in getattr(action, "option_strings", []):
            if opt not in ("-h", "--help"):
                opts.append(opt)
    return sorted(set(opts))


def _cli_root_name(parser: argparse.ArgumentParser) -> str:
    prog = str(getattr(parser, "prog", "") or "cli").strip()
    return prog.split()[0] if prog else "cli"


def _cmd_aliases_for(cli: str) -> dict:
    if cli == "gtask":
        return GTASK_CMD_ALIASES
    if cli == "gauto":
        return GAUTO_CMD_ALIASES
    return {}


def _quick_tip(cli: str) -> str:
    if cli == "gtask":
        return "Run `gtask snapshot --json` for full state or `gtask capabilities --json` for all commands."
    if cli == "gauto":
        return "Run `gauto tabs --json` / `gauto status` or `gauto capabilities --json` for all commands."
    return f"Run `{cli} --help` or `{cli} capabilities --json`."


def nested_action_hint(cli: str, subcmd: str, bad: str) -> str:
    """Return a targeted hint for an unknown nested subcommand action, if known."""
    table = NESTED_CMD_ALIASES.get((cli, subcmd)) or {}
    return table.get(str(bad or "").strip().lower(), "")


def _diagnose_unknown_choice(parser: argparse.ArgumentParser, bad: str, cli: str) -> tuple:
    argv = sys.argv[1:]
    if len(argv) >= 2:
        nhint = nested_action_hint(cli, argv[0], bad)
        if nhint:
            return nhint, []
    choices = _extract_subparser_choices(parser)
    aliases = _cmd_aliases_for(cli)
    suggestions = difflib.get_close_matches(bad, choices, n=3, cutoff=0.5)
    if bad in aliases:
        return aliases[bad], suggestions
    if suggestions:
        joined = ", ".join(f"`{cli} {s}`" for s in suggestions)
        return f"Did you mean {joined}? {_quick_tip(cli)}", suggestions
    return f"Unknown command `{bad}`. {_quick_tip(cli)}", []


def _match_unknown_flags(flag_tokens: list, valid_opts: list) -> tuple:
    hints = []
    suggestions = []
    for tok in flag_tokens:
        if tok in COMMON_FLAG_ALIASES:
            hints.append(f"`{tok}` -> {COMMON_FLAG_ALIASES[tok]}")
        for match in difflib.get_close_matches(tok, valid_opts, n=2, cutoff=0.55):
            if match not in suggestions:
                suggestions.append(match)
    return hints, suggestions


def _find_active_subparser(parser: argparse.ArgumentParser, argv: list):
    for action in getattr(parser, "_actions", []):
        if isinstance(action, argparse._SubParsersAction):
            for idx, tok in enumerate(argv):
                if tok in action.choices:
                    return idx, tok, action.choices[tok]
    return -1, "", None


def _diagnose_unrecognized_args(parser: argparse.ArgumentParser, tail: str, cli: str) -> tuple:
    tokens = tail.strip().split()
    flag_tokens = [t.split("=", 1)[0] for t in tokens if t.startswith("-")]
    argv = sys.argv[1:]
    sub_idx, sub_name, sub_parser = _find_active_subparser(parser, argv)
    first_flag_idx = next((i for i, t in enumerate(argv) if t.startswith("-")), -1)
    if sub_parser is None and _extract_subparser_choices(parser) and flag_tokens:
        joined = " ".join(flag_tokens)
        return f"Place flags after the subcommand (e.g. `{cli} <cmd> {joined}`). {_quick_tip(cli)}", []
    if sub_parser is not None and first_flag_idx != -1 and first_flag_idx < sub_idx:
        joined = " ".join(flag_tokens)
        return f"Place flags after the subcommand (e.g. `{cli} {sub_name} {joined}`). {_quick_tip(cli)}", []
    target_parser = sub_parser if sub_parser is not None else parser
    prog_hint = target_parser.prog
    hints, suggestions = _match_unknown_flags(flag_tokens, _extract_option_strings(target_parser))
    if hints:
        return f"Flag hint: {'; '.join(hints)}. Run `{prog_hint} --help`.", suggestions
    if suggestions:
        joined = ", ".join(f"`{s}`" for s in suggestions)
        return f"Did you mean {joined}? Run `{prog_hint} --help` or `{cli} capabilities --json`.", suggestions
    return f"Check valid flags with `{prog_hint} --help` or `{cli} capabilities --json`.", []


def diagnose_cli_error(parser: argparse.ArgumentParser, message: str) -> tuple:
    """Return (hint, suggestions) for an argparse error message."""
    cli = _cli_root_name(parser)
    m_choice = _INVALID_CHOICE_RE.search(message)
    if m_choice:
        return _diagnose_unknown_choice(parser, m_choice.group(1), cli)
    m_unrec = _UNRECOGNIZED_RE.search(message)
    if m_unrec:
        return _diagnose_unrecognized_args(parser, m_unrec.group(1), cli)
    if "the following arguments are required" in message:
        return f"Missing required argument. Run `{parser.prog} --help`. {_quick_tip(cli)}", []
    return f"Run `{parser.prog} --help`. {_quick_tip(cli)}", []


class SelfGuidingArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that emits actionable hints and optional JSON on CLI misuse."""

    def error(self, message: str) -> None:
        cli = _cli_root_name(self)
        hint, suggestions = diagnose_cli_error(self, message)
        usage = self.format_usage().strip()
        if "--json" in sys.argv[1:]:
            doc = {
                "ok": False,
                "error": {
                    "code": "ERR_CLI_USAGE",
                    "message": message,
                    "hint": hint,
                    "suggestions": suggestions,
                    "usage": usage,
                },
            }
            print(json.dumps(doc, ensure_ascii=False, indent=2))
            self.exit(2)
        print(usage, file=sys.stderr)
        print(f"[{cli}] ERROR (ERR_CLI_USAGE): {message}", file=sys.stderr)
        print(f"[{cli}] Hint: {hint}", file=sys.stderr)
        self.exit(2)


def _describe_action(action: argparse.Action) -> dict:
    takes_value = action.nargs != 0 and not isinstance(
        action, (argparse._StoreTrueAction, argparse._StoreFalseAction, argparse._CountAction)
    )
    entry = {
        "names": list(action.option_strings) if action.option_strings else [action.dest],
        "takes_value": takes_value,
        "help": str(action.help or "").strip(),
    }
    if action.choices:
        entry["choices"] = list(action.choices)
    if action.required:
        entry["required"] = True
    return entry


def _extract_subcommands(action: argparse._SubParsersAction) -> dict:
    help_map = {ca.dest: str(ca.help or "").strip() for ca in getattr(action, "_choices_actions", [])}
    return {name: _extract_parser_spec(subp, help_map.get(name, "")) for name, subp in action.choices.items()}


def _extract_parser_spec(parser: argparse.ArgumentParser, help_text: str = "") -> dict:
    flags = []
    positionals = []
    subcommands = {}
    for action in getattr(parser, "_actions", []):
        if isinstance(action, argparse._HelpAction):
            continue
        if isinstance(action, argparse._SubParsersAction):
            subcommands = _extract_subcommands(action)
        elif action.option_strings:
            flags.append(_describe_action(action))
        else:
            positionals.append(_describe_action(action))
    spec = {"help": help_text or str(parser.description or "").strip(), "flags": flags}
    if positionals:
        spec["positionals"] = positionals
    if subcommands:
        spec["subcommands"] = subcommands
    return spec


def build_capabilities_manifest(parser: argparse.ArgumentParser, cli_name: str, meta: dict) -> dict:
    """Build a zero-drift machine-readable manifest directly from an ArgumentParser."""
    root_spec = _extract_parser_spec(parser)
    return {
        "ok": True,
        "schema_version": 1,
        "cli": cli_name,
        "description": str(parser.description or "").strip(),
        "one_shot": list(meta.get("one_shot") or []),
        "exit_codes": dict(meta.get("exit_codes") or {}),
        "invariants": list(meta.get("invariants") or []),
        "commands": root_spec.get("subcommands") or {},
    }


def format_capabilities_text(manifest: dict) -> str:
    """Render a concise human-readable summary of a capabilities manifest."""
    cli = manifest.get("cli", "cli")
    cmds = manifest.get("commands") or {}
    lines = [f"[{cli}] Capabilities ({len(cmds)} commands; use `{cli} capabilities --json` for full schema):"]
    one_shot = manifest.get("one_shot") or []
    if one_shot:
        lines.append("  One-shot:")
        lines.extend(f"    - {item}" for item in one_shot)
    lines.append("  Commands:")
    for name, spec in cmds.items():
        flag_names = [f["names"][-1] for f in (spec.get("flags") or [])[:5]]
        flag_str = f" [{' '.join(flag_names)}]" if flag_names else ""
        lines.append(f"    - {name}{flag_str}: {spec.get('help', '')}")
    return "\n".join(lines)
