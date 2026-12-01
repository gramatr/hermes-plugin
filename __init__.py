"""grāmatr plugin for Hermes Agent (Nous Research).

Gives a Hermes agent the same per-session and per-turn grāmatr lifecycle a
human user's Claude Code session gets, entirely through direct host-side REST
calls (see :mod:`gramatr_plugin.lifecycle`, the Python counterpart of
``packages/opencode-plugin/src/index.ts``):

* ``on_session_start`` — ``POST /api/v1/session/start`` establishes the grāmatr
  session and loads the previous handoff.
* ``pre_llm_call`` — ``POST /api/v1/route`` classifies the turn, carrying the
  session; the rendered ``gmtr.intelligence.contract.v2`` packet is returned as
  ``{"context": ...}``. A session's first turn also carries the Tier 1 contract
  (generated from ``contracts/methodology/instruction-blocks.yaml``) and the
  previous handoff.
* ``post_llm_call`` — the turn closeout (response, turn feedback,
  classification and reflection signals, handoff save), off the hook thread.
* ``on_session_finalize`` — final handoff save and ``POST /api/v1/session/end``.
* ``pre_tool_call`` — the grāmatr git gate (:mod:`gramatr_plugin.git_gate`, the
  port of the Claude Code ``PreToolUse`` git-gate hook) on the ``terminal`` tool.

The plugin also registers ``hermes gramatr connect-mcp``
(:mod:`gramatr_plugin.mcp_setup`), which wires grāmatr's MCP server into the
active profile's config.yaml.

Context is delivered only by RETURNING it from ``pre_llm_call``. Hermes's
``ctx.inject_message()`` queues a new user turn (and needs
``allow_gateway_injection`` plus a session key outside the CLI), so it is not a
context-injection mechanism and is never used here.

The remaining registered hooks are log-only. Every handler fails open.
"""

from __future__ import annotations

import importlib.metadata
import logging
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from .client import RouteClient, RouteClientError
from .generated.instruction_blocks import (
    CLASSIFICATION_SUMMARY,
    CONTRACT_RULES,
    EFFORT_PHASES,
    MEMORY_RULES,
    QUALITY_GATE_REQUIREMENT,
    REQUIRED_FIELDS,
)
from .git_gate import pre_tool_call_decision
from .lifecycle import HermesLifecycle
from .mcp_setup import register_cli

__all__ = ["HERMES_TIER1_CONTRACT", "LIFECYCLE_HOOKS", "MCP_CLIENT_HEADER", "register"]

logger = logging.getLogger("gramatr.hermes")

HookHandler = Callable[..., object]

# Sent as `x-mcp-client` on every request to grāmatr's MCP server when a Hermes
# profile also mounts it (config.yaml `mcp_servers.gramatr.headers`). The MCP
# transport is stateless, so this header is how the server identifies Hermes on
# `tools/list` and withholds route_request/classification_feedback, which this
# plugin already calls over REST (REST_BYPASS_MCP_CLIENTS, #7658/#7660).
MCP_CLIENT_HEADER: dict[str, str] = {"x-mcp-client": "hermes"}

_HERMES_FRAMING = """# grāmatr (Hermes Agent)

This guidance arrives with the first turn of every Hermes session, from the
grāmatr plugin. It is generated from grāmatr's single contract source at build
time — not a static file in your project — so it cannot fall out of date between
grāmatr releases. Each turn is classified by grāmatr before you see it; the
per-turn packet is appended to the message."""


def _compose_tier1_contract() -> str:
    """Compose the Hermes Tier 1 contract from the generated sub-blocks.

    A short platform-specific framing header, then the shared generated
    instruction sub-blocks joined by blank lines — the sub-block VALUES are
    byte-identical to the TS platforms' (same ``instruction-blocks.yaml``).
    FEEDBACK_RULES and SUBAGENT_RULES are left out: they tell the model to call
    classification_feedback / route_request, which this plugin makes itself and
    a Hermes MCP connection is not offered (#7611/#7658).
    """
    sections = (
        _HERMES_FRAMING,
        CONTRACT_RULES,
        MEMORY_RULES,
        REQUIRED_FIELDS,
        EFFORT_PHASES,
        QUALITY_GATE_REQUIREMENT,
        CLASSIFICATION_SUMMARY,
    )
    return "\n\n".join(sections)


HERMES_TIER1_CONTRACT: str = _compose_tier1_contract()

# The Hermes hooks grāmatr registers (all members of
# ``hermes_cli.plugins.VALID_HOOKS``).
LIFECYCLE_HOOKS: tuple[str, ...] = (
    "on_session_start",
    "on_session_end",
    "on_session_finalize",
    "on_session_reset",
    "pre_tool_call",
    "pre_llm_call",
    "post_llm_call",
    "pre_verify",
    "pre_gateway_dispatch",
)


class PluginContext(Protocol):
    """Structural interface for the ctx Hermes passes to ``register``."""

    def register_hook(self, name: str, handler: HookHandler) -> None: ...


_MANIFEST_VERSION = re.compile(r"^version:\s*['\"]?([^'\"\s]+)", re.MULTILINE)


def _resolve_plugin_version() -> str | None:
    """Package metadata for a pip install; otherwise the ``version`` of the
    plugin.yaml beside this file (a git/directory install, the usual case)."""
    try:
        return importlib.metadata.version("gramatr-hermes-plugin")
    except importlib.metadata.PackageNotFoundError:
        pass
    try:
        manifest = (Path(__file__).parent / "plugin.yaml").read_text(encoding="utf-8")
    except OSError:
        return None
    match = _MANIFEST_VERSION.search(manifest)
    return match.group(1) if match else None


def _make_noop_handler(hook_name: str) -> HookHandler:
    """Build a log-only handler for ``hook_name`` with no side effects."""

    def _handler(*args: object, **kwargs: object) -> None:
        logger.debug("hermes hook fired", extra={"hook": hook_name})

    _handler.__name__ = f"gramatr_{hook_name}"
    return _handler


# Field names the Hermes ``pre_llm_call`` payload may carry the user's prompt
# under. Hermes passes ``user_message``; the others are defensive fallbacks.
_PROMPT_KEYS: tuple[str, ...] = ("user_message", "prompt", "message", "text")

# Module-level once-flag so a persistently-unreachable grāmatr degrades QUIETLY
# — one WARNING, then DEBUG — instead of spamming a line on every turn.
_route_degraded_logged = False


def _build_route_client() -> RouteClient:
    """Construct a per-turn :class:`RouteClient` (reads env fresh each call, so
    a rotated token is picked up on the next turn with no restart)."""
    return RouteClient()


def _extract_prompt(kwargs: dict[str, Any]) -> str:
    for key in _PROMPT_KEYS:
        value = kwargs.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _session_id(kwargs: dict[str, Any]) -> str | None:
    value = kwargs.get("session_id")
    return value if isinstance(value, str) and value else None


def _log_route_degraded_once(detail: str) -> None:
    global _route_degraded_logged
    if not _route_degraded_logged:
        _route_degraded_logged = True
        logger.warning(
            "gramatr route_request unavailable; per-turn context skipped "
            "(logged once, suppressed thereafter)",
            extra={"hook": "pre_llm_call", "detail": detail},
        )
    else:
        logger.debug(
            "gramatr route_request still unavailable; per-turn context skipped",
            extra={"hook": "pre_llm_call", "detail": detail},
        )


def _make_session_start_handler(lifecycle: HermesLifecycle) -> HookHandler:
    def _handler(*args: object, **kwargs: Any) -> None:
        session_id = _session_id(kwargs)
        if not session_id:
            return
        try:
            lifecycle.on_session_start(session_id)
        except Exception:  # noqa: BLE001 — never block a new session
            logger.exception("gramatr session start failed", extra={"hook": "on_session_start"})

    _handler.__name__ = "gramatr_on_session_start"
    return _handler


def _make_pre_llm_call_handler(lifecycle: HermesLifecycle) -> HookHandler:
    """Returns ``{"context": ...}`` on success and a plain ``{}`` on every
    failure path. Never raises — a Hermes turn proceeds even if grāmatr is
    entirely unreachable."""

    def _handler(*args: object, **kwargs: Any) -> dict[str, Any]:
        prompt = _extract_prompt(kwargs)
        if not prompt:
            return {}
        try:
            return lifecycle.pre_llm_call(_session_id(kwargs), prompt)
        except RouteClientError as exc:
            _log_route_degraded_once(str(exc))
            return {}
        except Exception as exc:  # noqa: BLE001 — a turn must never fail here
            _log_route_degraded_once(f"unexpected: {exc!r}")
            return {}

    _handler.__name__ = "gramatr_pre_llm_call"
    return _handler


def _make_post_llm_call_handler(lifecycle: HermesLifecycle) -> HookHandler:
    def _handler(*args: object, **kwargs: Any) -> None:
        session_id = _session_id(kwargs)
        if not session_id:
            return
        response = kwargs.get("assistant_response")
        try:
            lifecycle.post_llm_call(session_id, response if isinstance(response, str) else "")
        except Exception:  # noqa: BLE001 — never delay or fail the reply
            logger.exception("gramatr turn closeout failed", extra={"hook": "post_llm_call"})

    _handler.__name__ = "gramatr_post_llm_call"
    return _handler


def _make_session_finalize_handler(lifecycle: HermesLifecycle) -> HookHandler:
    def _handler(*args: object, **kwargs: Any) -> None:
        session_id = _session_id(kwargs)
        if not session_id:
            return
        try:
            lifecycle.on_session_finalize(session_id)
        except Exception:  # noqa: BLE001 — never block session teardown
            logger.exception("gramatr session end failed", extra={"hook": "on_session_finalize"})

    _handler.__name__ = "gramatr_on_session_finalize"
    return _handler


def _make_pre_tool_call_handler() -> HookHandler:
    """Returns ``{"action": "block", "message"}`` to veto a gated git command,
    ``None`` otherwise. Never raises — a gate bug must not block every tool."""

    def _handler(*args: object, **kwargs: Any) -> dict[str, str] | None:
        try:
            return pre_tool_call_decision(kwargs.get("tool_name"), kwargs.get("args"))
        except Exception:  # noqa: BLE001 — fail open
            logger.exception("gramatr git gate failed", extra={"hook": "pre_tool_call"})
            return None

    _handler.__name__ = "gramatr_pre_tool_call"
    return _handler


def register(ctx: PluginContext) -> None:
    """Entry point Hermes calls to wire grāmatr's hooks."""
    lifecycle = HermesLifecycle(
        session_start_context=HERMES_TIER1_CONTRACT,
        client_version=_resolve_plugin_version(),
        route_client_factory=lambda: _build_route_client(),
    )
    live: dict[str, HookHandler] = {
        "on_session_start": _make_session_start_handler(lifecycle),
        "pre_llm_call": _make_pre_llm_call_handler(lifecycle),
        "post_llm_call": _make_post_llm_call_handler(lifecycle),
        "on_session_finalize": _make_session_finalize_handler(lifecycle),
        "pre_tool_call": _make_pre_tool_call_handler(),
    }
    for hook_name in LIFECYCLE_HOOKS:
        ctx.register_hook(hook_name, live.get(hook_name) or _make_noop_handler(hook_name))
    register_cli(ctx)

    logger.info("gramatr hermes plugin registered", extra={"hooks": len(LIFECYCLE_HOOKS)})
