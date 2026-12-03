"""Mid-turn handoff checkpoint on a successful ``git commit`` (Unit 4, #7677).

Python port of the Claude Code ``PostToolUse`` ``git-commit-handoff`` hook, on
Hermes's ``post_tool_call`` (observer-only, timeout-bounded, fail-open —
``hermes_cli/plugins_dispatch.py``). Hermes already saves the handoff at every
turn's closeout (``HermesLifecycle.post_llm_call``), so this covers only the
narrower window within a long tool loop: a commit made mid-turn is
checkpointed before that turn ends, protecting against a crash or interrupt
between the commit and the closeout.

Success signal: read directly from NousResearch/hermes-agent's own terminal
tool source at the pinned commit (``8f81791``), not guessed.
``tools/terminal_tool_result.py:finalize_foreground_result`` always sets
``result_dict = {"output": ..., "exit_code": returncode, "error": None}``
for a command that actually ran (``returncode`` is the process's real exit
status; the error-path helpers in ``tools/terminal_tool.py`` such as
``_error_json`` instead set ``exit_code=-1`` or ``124`` with a non-null
``error``). So ``exit_code == 0`` is the exact, version-grounded success
check — the same field Hermes's own ``model_tools.py:_tool_result_observer_fields``
would otherwise have to infer less precisely from ``error``/failure-text
heuristics for the ``status`` kwarg.
"""

from __future__ import annotations

import json
from typing import Any

from .git_gate import TERMINAL_TOOL_NAMES, is_git_commit_command


def post_tool_call_checkpoint_decision(tool_name: object, args: object, result: object) -> bool:
    """Whether this ``post_tool_call`` firing is a successful ``git commit``
    on the terminal tool, warranting a ``reason: git-commit`` handoff save.

    Never raises: a malformed ``result`` (Hermes documents it as "always a
    JSON string", but a plugin must not trust that) is treated as "no".
    """
    if tool_name not in TERMINAL_TOOL_NAMES or not isinstance(args, dict):
        return False
    command = args.get("command")
    if not isinstance(command, str) or not command or not is_git_commit_command(command):
        return False
    if not isinstance(result, str) or not result:
        return False
    try:
        parsed: Any = json.loads(result)
    except ValueError:
        return False
    if not isinstance(parsed, dict):
        return False
    return parsed.get("exit_code") == 0
