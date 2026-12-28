#!/usr/bin/env python3
import ast
import hashlib
import json
import os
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

MAX_FILE_TOKENS = 5000
BYTES_PER_TOKEN = 4
MAX_FILE_BYTES = MAX_FILE_TOKENS * BYTES_PER_TOKEN
TOKEN_RATCHET_REL = "ops/file_token_ratchet.json"
MAX_OOB_PROBE_LINES = 150
OOB_PROBE_REL = "ops/norn_oob_probe.py"
IMMUTABLE_EVALUATORS_REL = "ops/immutable_evaluators.sha256"
IMMUTABLE_EVALUATOR_FILES = (
    "ops/norn_oob_probe.py",
    "task/meta_efficacy.py",
)
FORBIDDEN_OOB_IMPORT_ROOTS = frozenset({"task", "app", "swarm", "history"})
GUARDED_FILES = (
    "ops/verify-harness.sh",
    "ops/harnesscheck.py",
    "ops/norn_oob_probe.py",
    "ops/immutable_evaluators.sha256",
    "task/meta_efficacy.py",
    "ops/file_token_ratchet.json",
)
MAX_SKILL_MD_LINES = 150
MAX_SKILL_MD_BYTES = 12288
SKILL_SEDIMENT_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(?:changelog|history|version\s+history)\b", re.IGNORECASE)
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
    task_dir = REPO / "task"
    if task_dir.is_dir():
        targets.extend(sorted(task_dir.glob("*.py")))
    for cli_name in ("gauto", "gswarm", "ghistory", "gtask"):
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


def _load_token_ratchet() -> dict:
    p = REPO / TOKEN_RATCHET_REL
    if not p.is_file():
        return {}
    raw = json.loads(p.read_text(encoding="utf-8"))
    return {k: int(v) for k, v in raw.items() if isinstance(v, int)}


def _check_file_token_cap(rel_str: str, size_bytes: int, errs: list) -> None:
    cap = _load_token_ratchet().get(rel_str, MAX_FILE_BYTES)
    if size_bytes > cap:
        errs.append(
            f"{rel_str}: {size_bytes} B (~{size_bytes // BYTES_PER_TOKEN} tok) > cap {cap} B "
            f"(~{cap // BYTES_PER_TOKEN} tok; standard <= {MAX_FILE_TOKENS} tok / {MAX_FILE_BYTES} B)"
        )


def check_python_file(path: pathlib.Path, errs: list) -> None:
    raw_bytes = path.read_bytes()
    src = raw_bytes.decode("utf-8")
    rel = path.relative_to(REPO)
    _check_file_token_cap(str(rel), len(raw_bytes), errs)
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
    raw_bytes = path.read_bytes()
    src = raw_bytes.decode("utf-8")
    rel = path.relative_to(REPO) if path.is_relative_to(REPO) else path.name
    _check_file_token_cap(str(rel), len(raw_bytes), errs)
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


def verify_skill_md_content(rel: str, text: str) -> list:
    errs = []
    lines = text.splitlines()
    if len(lines) > MAX_SKILL_MD_LINES:
        errs.append(f"{rel}: {len(lines)} lines > {MAX_SKILL_MD_LINES}")
    size_bytes = len(text.encode("utf-8"))
    if size_bytes > MAX_SKILL_MD_BYTES:
        errs.append(f"{rel}: {size_bytes} bytes > {MAX_SKILL_MD_BYTES}")
    in_fence = False
    for idx, line in enumerate(lines, start=1):
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if not in_fence and SKILL_SEDIMENT_HEADING_RE.match(line):
            errs.append(f"{rel}:{idx}: forbidden changelog/history heading ({line.strip()})")
    return errs


def discover_skill_md_targets() -> list:
    return sorted(p for p in REPO.rglob("SKILL.md") if ".git" not in p.parts)


def check_skill_docs(errs: list) -> None:
    for path in discover_skill_md_targets():
        rel = str(path.relative_to(REPO))
        errs.extend(verify_skill_md_content(rel, path.read_text(encoding="utf-8")))


def parse_semver(ver: str) -> tuple:
    parts = str(ver or "").strip().split(".")
    if len(parts) < 2 or not all(p.isdigit() for p in parts):
        return ()
    return tuple(int(p) for p in parts)


def verify_ext_version_bump(cur_ver: str, head_ver: str, changed_files: list) -> str:
    runtime_changed = [f for f in changed_files if not f.endswith(("README.md", "manifest.json"))]
    if not runtime_changed:
        return ""
    cur_t, head_t = parse_semver(cur_ver), parse_semver(head_ver)
    if not cur_t:
        return f"extension/manifest.json: invalid semver version {cur_ver!r}"
    if head_t and cur_t <= head_t:
        return f"extension/manifest.json: extension runtime files changed ({', '.join(runtime_changed[:3])}) without bumping version ({cur_ver} <= HEAD {head_ver})"
    return ""


def check_extension_version_bump(errs: list) -> None:
    manifest_path = REPO / "extension" / "manifest.json"
    if not manifest_path.exists():
        errs.append("missing extension/manifest.json")
        return
    cur_ver = str(json.loads(manifest_path.read_text(encoding="utf-8")).get("version") or "")
    if not parse_semver(cur_ver):
        errs.append(f"extension/manifest.json: invalid semver version {cur_ver!r}")
        return
    diff = subprocess.run(["git", "diff", "--name-only", "HEAD", "--", "extension"], cwd=str(REPO), capture_output=True, text=True)
    if diff.returncode != 0:
        return
    changed = [ln.strip() for ln in diff.stdout.splitlines() if ln.strip()]
    if not changed:
        return
    prefix = subprocess.run(["git", "rev-parse", "--show-prefix"], cwd=str(REPO), capture_output=True, text=True)
    rel_manifest = f"{prefix.stdout.strip()}extension/manifest.json"
    head_show = subprocess.run(["git", "show", f"HEAD:{rel_manifest}"], cwd=str(REPO), capture_output=True, text=True)
    if head_show.returncode != 0:
        return
    head_ver = str(json.loads(head_show.stdout).get("version") or "")
    msg = verify_ext_version_bump(cur_ver, head_ver, changed)
    if msg:
        errs.append(msg)


def verify_oob_probe_content(rel: str, text: str) -> list:
    errs = []
    lines = text.splitlines()
    if len(lines) > MAX_OOB_PROBE_LINES:
        errs.append(f"{rel}: {len(lines)} lines > {MAX_OOB_PROBE_LINES}")
    tree = ast.parse(text, filename=rel)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in FORBIDDEN_OOB_IMPORT_ROOTS:
                    errs.append(f"{rel}:{node.lineno}: forbidden non-stdlib import {alias.name!r}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".", 1)[0]
            if root in FORBIDDEN_OOB_IMPORT_ROOTS:
                errs.append(f"{rel}:{node.lineno}: forbidden non-stdlib import from {node.module!r}")
    return errs


def check_oob_probe(errs: list) -> None:
    probe = REPO / OOB_PROBE_REL
    if not probe.is_file():
        errs.append(f"missing {OOB_PROBE_REL}")
        return
    text = probe.read_text(encoding="utf-8")
    errs.extend(verify_oob_probe_content(OOB_PROBE_REL, text))
    check_python_file(probe, errs)
    if OOB_PROBE_REL not in GUARDED_FILES:
        errs.append(f"ops/harnesscheck.py: {OOB_PROBE_REL} missing from GUARDED_FILES")
    rg_path = REPO / "task" / "repo_guard.py"
    if rg_path.is_file():
        rg_txt = rg_path.read_text(encoding="utf-8")
        if f"\"{OOB_PROBE_REL}\"" not in rg_txt:
            errs.append(f"task/repo_guard.py: {OOB_PROBE_REL} missing from GUARDRAIL_CONFIGS")


def file_sha256(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_immutable_evaluators(repo: pathlib.Path, manifest_rel: str = IMMUTABLE_EVALUATORS_REL) -> list:
    errs = []
    manifest = repo / manifest_rel
    if not manifest.is_file():
        return [f"missing {manifest_rel} (update requires human-authorized guarded flow)"]
    entries = {}
    for idx, raw in enumerate(manifest.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0].lower()):
            errs.append(f"{manifest_rel}:{idx}: malformed sha256 entry")
            continue
        entries[parts[1].strip()] = parts[0].lower()
    for rel in IMMUTABLE_EVALUATOR_FILES:
        if rel not in entries:
            errs.append(f"{manifest_rel}: missing required evaluator entry {rel}")
            continue
        target = repo / rel
        if not target.is_file():
            errs.append(f"{manifest_rel}: target file missing {rel}")
            continue
        actual = file_sha256(target)
        if actual != entries[rel]:
            errs.append(
                f"{rel}: SHA-256 mismatch (actual {actual[:12]} != manifest {entries[rel][:12]}); "
                f"unapproved edit requires human-authorized update of {manifest_rel}"
            )
    return errs


def write_immutable_evaluators_manifest(repo: pathlib.Path, manifest_rel: str = IMMUTABLE_EVALUATORS_REL) -> pathlib.Path:
    lines = [f"{file_sha256(repo / rel)}  {rel}" for rel in IMMUTABLE_EVALUATOR_FILES]
    manifest = repo / manifest_rel
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest


def main() -> None:
    if "--update-evaluator-hashes" in sys.argv[1:]:
        if os.environ.get("ALLOW_HARNESS_CONFIG_EDIT") != "1":
            print("FAIL: --update-evaluator-hashes requires human-authorized ALLOW_HARNESS_CONFIG_EDIT=1")
            sys.exit(2)
        out = write_immutable_evaluators_manifest(REPO)
        print(f"OK: updated {out.relative_to(REPO)}")
        return
    errs = []
    check_agents_md(errs)
    check_skill_docs(errs)
    check_oob_probe(errs)
    errs.extend(verify_immutable_evaluators(REPO))
    for p in discover_py_targets():
        check_python_file(p, errs)
    check_all_js(errs)
    check_extension_version_bump(errs)
    if errs:
        for e in errs:
            print("FAIL:", e)
        sys.exit(2)
    print("OK: harnesscheck passed (AST complexity, nesting, zero-global, <=5000-token/20KB cap + ratchet, immutable evaluator SHA-256, extension JS syntax, AGENTS.md & SKILL.md gates).")


if __name__ == "__main__":
    main()
