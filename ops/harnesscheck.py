#!/usr/bin/env python3
import ast
import pathlib
import re
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent
PY_TARGETS = [REPO / "app" / "supervisor.py", REPO / "app" / "tab_pool.py", REPO / "app" / "state_store.py", REPO / "app" / "cdp_client.py", REPO / "gauto"]
JS_TARGET = REPO / "app" / "page_reflex.js"

MAX_PY_FILE_LINES = 500
MAX_JS_FILE_LINES = 400
MAX_CYCLO = 15
MAX_COGNITIVE = 15
MAX_NESTING = 4
MAX_PARAMS = 5


def calc_complexity(fn: ast.AST):
    cyclo = 1
    cog = 0
    max_nest = 0

    def walk(node, depth):
        nonlocal cyclo, cog, max_nest
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.With, ast.AsyncWith)):
            cyclo += 1
            cog += 1 + depth
            max_nest = max(max_nest, depth + 1)
            for child in ast.iter_child_nodes(node):
                if isinstance(node, ast.If) and child in node.orelse and len(node.orelse) == 1 and isinstance(child, ast.If):
                    walk(child, depth)  # elif does not deepen nesting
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
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            walk(child, depth)

    for stmt in getattr(fn, "body", []):
        walk(stmt, 0)
    return cyclo, cog, max_nest


def check_python_file(path: pathlib.Path, errs: list):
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


def check_js_file(path: pathlib.Path, errs: list):
    src = path.read_text(encoding="utf-8")
    lines = src.splitlines()
    rel = path.relative_to(REPO)
    if len(lines) > MAX_JS_FILE_LINES:
        errs.append(f"{rel}: {len(lines)} lines > {MAX_JS_FILE_LINES}")
    if re.search(r"DANGER_RE|PROMPT_CUE_RE|EXACT_CONFIRM_RE|NEGATIVE_BTN_RE", src):
        errs.append(f"{rel}: forbidden text-regex button heuristic detected (see ADR-001)")
    if "remy-confirmation-card-v2" not in src or "primary-button" not in src:
        errs.append(f"{rel}: missing structural remy-confirmation-card-v2 primary-button locator")


def check_agents_md(errs: list):
    agents = REPO / "AGENTS.md"
    txt = agents.read_text(encoding="utf-8")
    lines = txt.splitlines()
    if len(lines) > 150:
        errs.append(f"AGENTS.md: {len(lines)} lines > 150")
    if re.search(r"[\u200b-\u200f\u202a-\u202e\ufeff]", txt):
        errs.append("AGENTS.md: contains invisible Unicode control characters")


def main():
    errs = []
    check_agents_md(errs)
    for p in PY_TARGETS:
        check_python_file(p, errs)
    check_js_file(JS_TARGET, errs)
    if errs:
        for e in errs:
            print("FAIL:", e)
        sys.exit(2)
    print("OK: harnesscheck passed (AST complexity, nesting, zero-global, structural JS locator, AGENTS.md budget).")


if __name__ == "__main__":
    main()
