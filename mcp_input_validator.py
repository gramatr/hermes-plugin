"""grāmatr MCP tool input validation for Hermes's ``pre_tool_call`` hook.

Python port of Step 1 of ``packages/mcp/src/hooks/input-validator.ts`` (the
Claude Code / Codex ``PreToolUse`` hook) — a required-field presence check on
grāmatr's own MCP tools, driven by the generated ``TOOL_INPUT_RULES``
(:mod:`gramatr_plugin.generated.tool_input_rules`, from
``contracts/config/tool-input-rules.yaml``). Step 2 of that TS hook (a regex
lint banning hard-coded enum literals in ``packages/*/src/*.ts``) is a
gramatr-monorepo maintainer guard, not a user feature, and is deliberately
NOT ported here — it means nothing in a Hermes user's own project (#7677
Unit 6, AC 6.3).

Confirmed live against a real Hermes v0.23.5 install (not assumed from
Claude Code's own ``mcp__plugin_<plugin>_<server>__<tool>`` convention, which
does NOT apply to Hermes): Hermes registers grāmatr's MCP server as
``mcp__gramatr__<tool>`` — a plain ``mcp__<server>__<tool>`` namespacing with
the literal server name ``gramatr``, nothing plugin-specific.

Value is deliberately low and known to be low (per the issue's own
"worth building at all?" open question): the server's ``validateEntityType``
/ required-param checks are the authoritative gate and already reject bad
input. This only saves one round trip on an outright-missing field, and only
once a Hermes profile actually mounts grāmatr's MCP server
(:mod:`gramatr_plugin.mcp_setup`'s ``connect-mcp``). Built anyway per the
issue's recorded 2026-12-02 decision: build it, done last, for full parity
rather than ``not_applicable``.
"""

from __future__ import annotations

from .generated.tool_input_rules import TOOL_INPUT_RULES

#: The one MCP server name grāmatr's own tools are ever registered under on
#: Hermes — confirmed live (see module docstring). Unlike Claude Code's
#: plugin install, there is no second, plugin-namespaced form to allow for.
_GRAMATR_MCP_SERVER_NAME = "gramatr"


def _resolve_tool_name(full_name: str) -> str | None:
    """The short tool name to check against ``TOOL_INPUT_RULES``, or ``None``
    when ``full_name`` is unambiguously some OTHER MCP server's tool.

    Mirrors ``isOtherServersMcpTool`` + ``extractToolShortName`` in
    input-validator.ts: a genuine ``mcp__<server>__<tool>`` name (always
    literal ``mcp`` as the first segment) whose server segment is not
    grāmatr's own is a different server's tool, even when its short name
    collides with one of grāmatr's (e.g. another server's own
    ``create_entity``) — never validated against grāmatr's schema. Any other
    shape (a bare short name, or a synthetic name with no literal ``mcp``
    prefix) was never ambiguous and is checked as-is.
    """
    parts = full_name.split("__")
    if len(parts) >= 3 and parts[0] == "mcp":
        if parts[1] != _GRAMATR_MCP_SERVER_NAME:
            return None
        return "__".join(parts[2:])
    return full_name


def mcp_input_validation_decision(tool_name: object, args: object) -> dict[str, str] | None:
    """Hermes ``pre_tool_call`` result: ``{"action": "block", "message"}`` to
    veto a grāmatr MCP tool call missing a required field, ``None``
    otherwise (allow — including every non-grāmatr tool, and a grāmatr tool
    with no rules, i.e. not a mapping key in ``TOOL_INPUT_RULES`` at all).

    Checks presence/non-emptiness only — the same scope as ``validate()`` in
    input-validator.ts. Never raises: a malformed ``args`` is treated as
    "nothing to check", not an error.
    """
    if not isinstance(tool_name, str) or not tool_name:
        return None
    short_name = _resolve_tool_name(tool_name)
    if short_name is None:
        return None
    required_fields = TOOL_INPUT_RULES.get(short_name)
    if not required_fields:
        return None
    if not isinstance(args, dict):
        return {
            "action": "block",
            "message": f'Missing required field "{required_fields[0]}" for {short_name}. Provide a non-empty value.',
        }
    for field in required_fields:
        value = args.get(field)
        if value is None or value == "":
            return {
                "action": "block",
                "message": f'Missing required field "{field}" for {short_name}. Provide a non-empty value.',
            }
    return None
