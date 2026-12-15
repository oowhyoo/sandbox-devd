#!/usr/bin/env python3
import ast
import pathlib
import re
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
CORE_EXT_JS = REPO / "extension" / "reflex_core.js"
BANNED_REGEX_RE = re.compile(r"DANGER_RE|DANGER_DIALOG_RE|PROMPT_CUE_RE|EXACT_CONFIRM_RE|NEGATIVE_BTN_RE|COMMAND_ONLY_CUE_RE")
PIXEL_THRESHOLD_RE = re.compile(
    r"(?:\.(?:width|height|left|top|right|bottom|clientWidth|clientHeight|offsetWidth|offsetHeight)\s*(?:[<>]=?|[!=]==?)\s*(?!0(?:\.0+)?\b)\d+(?:\.\d+)?)"
    r"|(?:\b(?!0(?:\.0+)?\b)\d+(?:\.\d+)?\s*(?:[<>]=?|[!=]==?)\s*[a-zA-Z0-9_$.()]+\.(?:width|height|left|top|right|bottom|clientWidth|clientHeight|offsetWidth|offsetHeight)\b)"
)

MAX_PY_FILE_LINES = 800
MAX_JS_FILE_LINES = 800
MAX_CYCLO = 15
MAX_COGNITIVE = 15
MAX_NESTING = 4
MAX_PARAMS = 5


def discover_py_targets() -> list:
    targets = sorted((REPO / "app").glob("*.py"))
    swarm_dir = REPO / "swarm"
    if swarm_dir.is_dir():
        targets.extend(sorted(swarm_dir.glob("*.py")))
    history_dir = REPO / "history"
    if history_dir.is_dir():
        targets.extend(sorted(history_dir.glob("*.py")))
    for cli_name in ("gauto", "gswarm", "ghistory"):
        cli_path = REPO / cli_name
        if cli_path.is_file():
            targets.append(cli_path)
    return targets


def calc_complexity(fn: ast.AST) -> tuple:
    cyclo, cog, max_nest = 1, 0, 0

    def walk(node, depth):
        nonlocal cyclo, cog, max_nest
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.With, ast.AsyncWith)):
            cyclo += 1
            cog += 1 + depth
            max_nest = max(max_nest, depth + 1)
            for child in ast.iter_child_nodes(node):
                if isinstance(node, ast.If) and child in node.orelse and len(node.orelse) == 1 and isinstance(child, ast.If):
                    walk(child, depth)
                else:
                    walk(child, depth + 1)
            return
        if isinstance(node, ast.BoolOp):
            cyclo += len(node.values) - 1
            cog += 1
        elif isinstance(node, ast.IfExp):
            cyclo += 1
            cog += 1 + depth
        elif isinstance(node, ast.comprehension):
            cyclo += 1 + len(node.ifs)
            cog += 1 + len(node.ifs)
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                walk(child, depth)

    for stmt in getattr(fn, "body", []):
        walk(stmt, 0)
    return cyclo, cog, max_nest


def check_python_file(path: pathlib.Path, errs: list) -> None:
    src = path.read_text(encoding="utf-8")
    lines = src.splitlines()
    rel = path.relative_to(REPO)
    if len(lines) > MAX_PY_FILE_LINES:
        errs.append(f"{rel}: {len(lines)} lines > {MAX_PY_FILE_LINES}")
    tree = ast.parse(src, filename=str(rel))
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            errs.append(f"{rel}:{node.lineno}: forbidden module-level 'global' statement")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = [a for a in node.args.args if a.arg not in ("self", "cls")]
            if len(args) > MAX_PARAMS:
                errs.append(f"{rel}:{node.lineno} {node.name}: params {len(args)} > {MAX_PARAMS}")
            cyclo, cog, nest = calc_complexity(node)
            if cyclo > MAX_CYCLO:
                errs.append(f"{rel}:{node.lineno} {node.name}: cyclomatic {cyclo} > {MAX_CYCLO}")
            if cog > MAX_COGNITIVE:
                errs.append(f"{rel}:{node.lineno} {node.name}: cognitive {cog} > {MAX_COGNITIVE}")
            if nest > MAX_NESTING:
                errs.append(f"{rel}:{node.lineno} {node.name}: nesting {nest} > {MAX_NESTING}")


def check_js_file(path: pathlib.Path, require_structural: bool, errs: list) -> None:
    src = path.read_text(encoding="utf-8")
    lines = src.splitlines()
    rel = path.relative_to(REPO) if path.is_relative_to(REPO) else path.name
    if len(lines) > MAX_JS_FILE_LINES:
        errs.append(f"{rel}: {len(lines)} lines > {MAX_JS_FILE_LINES}")
    if BANNED_REGEX_RE.search(src):
        errs.append(f"{rel}: forbidden text-regex button heuristic detected (see ADR-001)")
    if PIXEL_THRESHOLD_RE.search(src):
        errs.append(f"{rel}: forbidden pixel-threshold layout heuristic detected (see ADR-001)")
    if "chrome.runtime.reload(" in src:
        errs.append(f"{rel}: forbidden chrome.runtime.reload() call (Chromium 156 disables unpacked extension)")
    if "Runtime.evaluate" in src:
        errs.append(f"{rel}: forbidden MAIN-world CDP Runtime.evaluate call (see ADR-004)")
    if require_structural and ("remy-confirmation-card-v2" not in src or "primary-button" not in src):
        errs.append(f"{rel}: missing structural remy-confirmation-card-v2 primary-button locator")
    chk = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
    if chk.returncode != 0:
        errs.append(f"{rel}: node --check syntax error: {chk.stderr.strip()}")


def check_all_js(errs: list) -> None:
    stray_app_js = sorted((REPO / "app").glob("*.js"))
    if stray_app_js:
        errs.append(f"forbidden duplicate app/*.js scripts present (use extension/ only): {[p.name for p in stray_app_js]}")
    if not CORE_EXT_JS.exists():
        errs.append("missing single-source extension/reflex_core.js")
        return
    for p in sorted((REPO / "extension").glob("*.js")):
        check_js_file(p, p == CORE_EXT_JS, errs)


def check_agents_md(errs: list) -> None:
    agents = REPO / "AGENTS.md"
    txt = agents.read_text(encoding="utf-8")
    lines = txt.splitlines()
    if len(lines) > 150:
        errs.append(f"AGENTS.md: {len(lines)} lines > 150")
    if re.search(r"[\u200b-\u200f\u202a-\u202e\ufeff]", txt):
        errs.append("AGENTS.md: contains invisible Unicode control characters")


def main() -> None:
    errs = []
    check_agents_md(errs)
    for p in discover_py_targets():
        check_python_file(p, errs)
    check_all_js(errs)
    if errs:
        for e in errs:
            print("FAIL:", e)
        sys.exit(2)
    print("OK: harnesscheck passed (AST complexity, nesting, zero-global, single-source extension JS <=800L + syntax, AGENTS.md budget).")


if __name__ == "__main__":
    main()
