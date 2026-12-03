"""Quality Gate enforcement for Hermes's ``pre_tool_call`` hook.

Python port of the free-text-criteria half of
``packages/mcp/src/hooks/task-quality-gate.ts``, applied to Hermes's
``kanban_create`` tool (#7677 Unit 5, decision recorded in issue #7677:
block, matching Claude Code's ``TaskCreate`` gate rather than the softer
``approve`` escalation).

Hermes has two "task" concepts and only one is gated:

* ``todo_list`` (``tools/todo_tool.py``) — an in-memory per-session
  checklist with no metadata field. **Never gated** — it is not the analog
  of a Quality-Gated task and gating it would break normal Hermes use.
* ``kanban_create`` (``tools/kanban_tools_schemas.py``) — durable,
  multi-agent work items. Its ``body`` field is documented as "Opening
  post: full spec, acceptance criteria, links" — the real analog of a
  Claude Code task carrying a Quality Gate. **Gated.**

``kanban_create.body`` is free text, so only the ``QG-C#:``/``QG-A#:``
line-prefix convention ``task-quality-gate.ts`` uses as its
``task_description`` fallback applies here — there is no structured
``quality_gate_criteria`` metadata field on this tool. Validation mirrors
``validateQualityGate``/``parseCriteriaFromDescription`` exactly: at least
4 criteria, each 8-12 words (``MIN_CRITERION_WORDS``/``MAX_CRITERION_WORDS``,
generated from the same ``contracts/config/quality-gate-criteria.yaml`` the
TS hook reads — see ``generated/quality_gate_criteria.py``), and at least
one anti-criterion.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .generated.quality_gate_criteria import MAX_CRITERION_WORDS, MIN_CRITERION_WORDS

MIN_CRITERIA = 4

KANBAN_CREATE_TOOL_NAME = "kanban_create"


@dataclass(frozen=True)
class GateDecision:
    allow: bool
    reason: str = ""


_ALLOW = GateDecision(allow=True)

DENY_MESSAGE = "\n".join(
    [
        "Quality Gate criteria required before creating a kanban item.",
        "Format:",
        f"  - Minimum {MIN_CRITERIA} criteria, {MIN_CRITERION_WORDS}-{MAX_CRITERION_WORDS} words each, "
        "describing the ideal end STATE (not actions)",
        "  - At least 1 anti-criterion: what must NOT happen",
        "",
        "Example:",
        '  QG-C1: "Rate limiter enforces 100 requests per minute per user"',
        '  QG-A1: "No request is silently dropped without a logged error"',
        "",
        "Call kanban_create again with QG-C#:/QG-A#: lines in the body.",
    ]
)

_CRITERION_LINE_PREFIX = re.compile(r"^(QG-[CA]\d+|ISC-A\d+)\s*:\s*", re.IGNORECASE)
_ANTI_ID_PATTERN = re.compile(r"^(QG-A|ISC-A)", re.IGNORECASE)
_ANTI_TEXT_PATTERNS = (
    re.compile(r"\bNOT\b"),
    re.compile(r"must not\b", re.IGNORECASE),
    re.compile(r"anti-criterion", re.IGNORECASE),
    re.compile(r"\bnever\b", re.IGNORECASE),
)


@dataclass(frozen=True)
class Criterion:
    id: str
    text: str


def parse_criteria_from_body(body: str | None) -> list[Criterion]:
    """Extract ``QG-C#:``/``QG-A#:`` lines from a kanban ``body``.

    Lines without a recognised ID prefix are prose and ignored — this
    mirrors ``parseCriteriaFromDescription`` in ``task-quality-gate.ts``
    exactly, to avoid false-positive "criteria" from ordinary multi-line
    kanban descriptions.
    """
    if not body:
        return []
    criteria: list[Criterion] = []
    for raw_line in body.splitlines():
        line = re.sub(r"^[-*•]\s*", "", raw_line.strip())
        id_match = _CRITERION_LINE_PREFIX.match(line)
        if not id_match:
            continue
        criterion_id = id_match.group(1).upper()
        text = line[id_match.end() :].strip()
        text = re.sub(r'^"(.*)"$', r"\1", text).strip()
        if text:
            criteria.append(Criterion(id=criterion_id, text=text))
    return criteria


def is_anti_criterion(criterion: Criterion) -> bool:
    if _ANTI_ID_PATTERN.match(criterion.id):
        return True
    return any(pattern.search(criterion.text) for pattern in _ANTI_TEXT_PATTERNS)


def word_count(text: str) -> int:
    return len(text.split()) if text else 0


def validate_kanban_body(body: str | None) -> GateDecision:
    criteria = parse_criteria_from_body(body)

    if len(criteria) < MIN_CRITERIA:
        return GateDecision(False, DENY_MESSAGE)

    for criterion in criteria:
        words = word_count(criterion.text)
        if words < MIN_CRITERION_WORDS or words > MAX_CRITERION_WORDS:
            return GateDecision(False, DENY_MESSAGE)

    if not any(is_anti_criterion(c) for c in criteria):
        return GateDecision(False, DENY_MESSAGE)

    return _ALLOW


def pre_tool_call_decision(tool_name: object, args: object) -> dict[str, str] | None:
    """Hermes ``pre_tool_call`` result: ``{"action": "block", "message"}`` or ``None``.

    Only ``kanban_create`` is ever evaluated. ``todo_list`` and every other
    tool pass through untouched, by construction (an explicit equality
    check against ``KANBAN_CREATE_TOOL_NAME``, not a deny-list).
    """
    if tool_name != KANBAN_CREATE_TOOL_NAME or not isinstance(args, dict):
        return None
    body = args.get("body")
    decision = validate_kanban_body(body if isinstance(body, str) else None)
    if decision.allow:
        return None
    return {"action": "block", "message": decision.reason}
