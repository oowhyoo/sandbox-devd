"""Stage-scoped on-demand engineering protocols and two-axis L2 Critic gating.

Pure, deterministic, zero-I/O module keeping default worker prompts lean while
injecting concise TDD / diagnosing-bugs protocols only when mission stage matches,
and enforcing two-axis (Standards + Spec) L2 Critic verification.
"""

import re
from typing import Optional, Sequence

CRITIC_AXES = ("standards", "spec")

TDD_PROTOCOL_NAME = "tdd"
DIAGNOSING_BUGS_PROTOCOL_NAME = "diagnosing-bugs"

TDD_PROTOCOL_BLOCK = (
    "[Protocol: tdd] Red-green vertical slices at public seams: "
    "write 1 failing behavior test first (confirm red for the right reason) -> "
    "minimal green code -> verify target suite; never mock internals or weaken assertions."
)

DIAGNOSING_BUGS_PROTOCOL_BLOCK = (
    "[Protocol: diagnosing-bugs] No band-aid fixes: "
    "reproduce with a tight red-capable signal -> isolate the failing invariant via falsifiable hypotheses -> "
    "apply minimal root fix + seam regression test -> re-run repro and remove debug logs."
)

_CODE_TASK_TYPES = frozenset({
    "feature",
    "feat",
    "bugfix",
    "bug",
    "fix",
    "code",
    "impl",
    "implementation",
    "refactor",
})

_NON_CODE_TASK_TYPES = frozenset({
    "doc",
    "docs",
    "documentation",
    "audit",
    "review",
    "research",
    "analysis",
    "report",
    "ops",
    "plan",
    "planning",
    "spec",
    "rfc",
    "triage",
    "digest",
    "patrol",
})

_NON_CODE_ID_PREFIXES = ("DOC-", "DOCS-", "AUDIT-", "RFC-", "RESEARCH-", "PLAN-", "REVIEW-")
_CODE_ID_PREFIXES = ("FEAT-", "BUG-", "FIX-")

_CODE_KEYWORD_RE = re.compile(
    r"\b(feat|feature|bug|bugfix|fix|fixes|regression|implement|refactor|patch|endpoint|handler|module|parser|unittest|pytest)\b",
    re.IGNORECASE,
)
_NON_CODE_KEYWORD_RE = re.compile(
    r"\b(doc|docs|documentation|readme|audit|research|report|rfc|proposal|survey|inventory|digest|changelog)\b",
    re.IGNORECASE,
)
_NON_INCIDENT_WAKE_TRIGGERS = frozenset({"rfc", "paradigm_rfc_reflection"})


def _normalize_reasons(raw: object, default_reason: str) -> list:
    if isinstance(raw, str):
        items = [raw.strip()] if raw.strip() else []
    elif isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw if str(x).strip()]
    else:
        items = []
    return items or [default_reason]


def _parse_axis_result(axis_name: str, raw: object) -> dict:
    if not isinstance(raw, dict):
        return {"passed": False, "reasons": [f"{axis_name}_axis_missing"]}
    passed = bool(raw.get("passed"))
    if passed:
        return {"passed": True, "reasons": []}
    return {"passed": False, "reasons": _normalize_reasons(raw.get("reasons"), f"{axis_name}_axis_failed")}


def _format_axis_diagnostic(label: str, result: dict) -> str:
    if result["passed"]:
        return f"{label}=PASS"
    joined = "; ".join(result["reasons"])
    return f"{label}=FAIL ({joined})"


def evaluate_critic_verdict(standards: dict, spec: dict, park_reason: str = "") -> dict:
    """Enforce two-axis L2 Critic gating: both Standards and Spec must pass for PASS."""
    std_res = _parse_axis_result("standards", standards)
    spec_res = _parse_axis_result("spec", spec)
    axes = {"standards": std_res, "spec": spec_res}
    failed_axes = [name for name in CRITIC_AXES if not axes[name]["passed"]]
    reject_reasons = {name: list(axes[name]["reasons"]) for name in failed_axes}
    park = str(park_reason or "").strip()
    if park:
        return {
            "verdict": "PARK",
            "passed": False,
            "axes": axes,
            "failed_axes": failed_axes,
            "reject_reasons": reject_reasons,
            "park_reason": park,
            "diagnostic": f"PARK [{park}]",
        }
    std_diag = _format_axis_diagnostic("STANDARDS_AXIS", std_res)
    spec_diag = _format_axis_diagnostic("SPEC_AXIS", spec_res)
    if not failed_axes:
        return {
            "verdict": "PASS",
            "passed": True,
            "axes": axes,
            "failed_axes": [],
            "reject_reasons": {},
            "diagnostic": f"PASS [{std_diag}; {spec_diag}]",
        }
    return {
        "verdict": "REJECT",
        "passed": False,
        "axes": axes,
        "failed_axes": failed_axes,
        "reject_reasons": reject_reasons,
        "diagnostic": f"REJECT [{std_diag}; {spec_diag}]",
    }


def build_critic_two_axis_rubric(mid: str) -> str:
    """Return concise two-axis Standards + Spec evaluation rubric for L2 Critic."""
    return (
        "STAGE 2 (Two-Axis Evaluation — evaluate independently, never merge axes): "
        "(a) STANDARDS_AXIS (PASS|FAIL): check repo REVIEW.md/AGENTS.md invariants, modularity, "
        "Fowler code smells (duplication, speculative generality, shotgun surgery, feature envy), and test integrity (no weakened assertions). "
        "(b) SPEC_AXIS (PASS|FAIL): check strict faithfulness to mission objective and done_criteria; "
        "flag skipped edge cases, unverified requirements, or silent scope drift. "
        f"STAGE 3 (3-Way Verdict — output exactly one of PASS | REJECT | PARK): "
        f"(a) PASS (requires BOTH STANDARDS_AXIS=PASS and SPEC_AXIS=PASS): run `devctl -- gtask mission done {mid} --verified --notes \"...\"`; "
        f"(b) REJECT (if EITHER axis fails): emit structured axis-specific failure reasons "
        f"(`STANDARDS_AXIS: PASS|FAIL <reasons>`; `SPEC_AXIS: PASS|FAIL <reasons>`) and record 1 concise root-cause retry note before returning mission to PENDING; "
        f"(c) PARK: transition unrecoverable or ambiguous mission to PARKED_NEEDS_DECISION."
    )


def _explicit_task_type(mission: dict) -> str:
    for key in ("task_type", "kind", "type"):
        val = str(mission.get(key) or "").strip().lower()
        if val:
            return val
    return ""


def _tag_classification(mission: dict) -> Optional[bool]:
    tags = mission.get("tags")
    if not isinstance(tags, (list, tuple)):
        return None
    norm = {str(t or "").strip().lower() for t in tags if str(t or "").strip()}
    if norm & _CODE_TASK_TYPES:
        return True
    if norm & _NON_CODE_TASK_TYPES:
        return False
    return None


def is_code_feature_or_bugfix_mission(mission: dict) -> bool:
    """Return True strictly for feature/bugfix code missions eligible for TDD injection."""
    if not isinstance(mission, dict) or bool(mission.get("read_only")):
        return False
    task_type = _explicit_task_type(mission)
    if task_type:
        return task_type in _CODE_TASK_TYPES
    tag_match = _tag_classification(mission)
    if tag_match is not None:
        return tag_match
    mid = str(mission.get("id") or "").strip().upper()
    if mid.startswith(_NON_CODE_ID_PREFIXES):
        return False
    if mid.startswith(_CODE_ID_PREFIXES):
        return True
    text = f"{mission.get('title') or ''} {mission.get('objective') or ''}".strip()
    if not text:
        return False
    if _CODE_KEYWORD_RE.search(text):
        return True
    if _NON_CODE_KEYWORD_RE.search(text):
        return False
    return False


def build_worker_protocol_block(mission: dict, attempt: Optional[int] = None) -> dict:
    """Select compact on-demand protocols for a worker mission stage (zero bloat by default)."""
    if not isinstance(mission, dict):
        return {"protocols": [], "text": ""}
    protocols = []
    blocks = []
    if is_code_feature_or_bugfix_mission(mission):
        protocols.append(TDD_PROTOCOL_NAME)
        blocks.append(TDD_PROTOCOL_BLOCK)
    eff_attempt = int(mission.get("attempts") or 0) if attempt is None else int(attempt)
    if eff_attempt >= 2:
        protocols.append(DIAGNOSING_BUGS_PROTOCOL_NAME)
        blocks.append(DIAGNOSING_BUGS_PROTOCOL_BLOCK)
    return {"protocols": protocols, "text": " ".join(blocks)}


def should_inject_diagnosis_for_wake(triggers: Sequence[str]) -> bool:
    """Return True when exception_wake carries at least one P0/incident/deadlock trigger."""
    cleaned = [str(t or "").strip().lower() for t in (triggers or ()) if str(t or "").strip()]
    if not cleaned:
        return False
    return any(t not in _NON_INCIDENT_WAKE_TRIGGERS for t in cleaned)


def build_exception_wake_protocol_block(triggers: Sequence[str]) -> str:
    """Inject concise diagnosing-bugs loop strictly on P0/incident exception_wake dispatches."""
    return DIAGNOSING_BUGS_PROTOCOL_BLOCK if should_inject_diagnosis_for_wake(triggers) else ""
