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
* ``on_session_delete`` — the same session end for sessions Hermes deletes or
  archives (the only end signal the API server gives, #7697).
* ``pre_tool_call`` — six independent checks on one hook, each failing open
  on its own: the grāmatr git gate (:mod:`gramatr_plugin.git_gate`, the port
  of the Claude Code ``PreToolUse`` git-gate hook) on the ``terminal`` tool;
  Quality Gate enforcement (:mod:`gramatr_plugin.kanban_quality_gate`, the
  port of ``task-quality-gate``) on ``kanban_create`` only — never
  ``todo_list``, which has no metadata field to carry criteria; a
  required-field presence check on any of grāmatr's own ``mcp__gramatr__*``
  tools (:mod:`gramatr_plugin.mcp_input_validator`, Step 1 of the Claude
  Code ``input-validator`` hook — #7677 Unit 6); on ``delegate_task``
  (#7677 Unit 3), a ``modify`` forwarding the calling turn's cached routed
  context (Quality Gate criteria included) to the delegated child — pure
  local state, no network call either way; on ``mcp__gramatr__save``
  (#7733), a ``modify`` injecting this session's own ``client_session_id``
  and ``gramatr_session_id`` when the model omitted them — the same fix,
  same reasoning, same ``save``-only scope as the Claude Code plugin's
  stdio-proxy fix (#7737); and the cross-project write guard
  (:mod:`gramatr_plugin.project_write_guard`, the port of
  ``project-write-guard`` — #7677 Unit 7) on ``write_file``/``patch``.
* ``post_tool_call`` — the mid-turn ``git-commit`` handoff checkpoint
  (:mod:`gramatr_plugin.git_commit_checkpoint`, the port of the Claude Code
  ``PostToolUse`` ``git-commit-handoff`` hook) on a successful ``git commit``,
  off the hook thread.
* ``pre_auxiliary_call`` — observes compression so the grāmatr session follows
  Hermes's session id across a compression rotation (no I/O, never blocks).

The plugin also registers ``hermes gramatr connect-mcp``
(:mod:`gramatr_plugin.mcp_setup`), which wires grāmatr's MCP server into the
active profile's config.yaml.

Context is delivered only by RETURNING it from ``pre_llm_call``. Hermes's
``ctx.inject_message()`` queues a new user turn (and needs
``allow_gateway_injection`` plus a session key outside the CLI), so it is not a
context-injection mechanism and is never used here.

Only hooks with a real handler are registered (least privilege): no log-only
registrations. Every handler fails open.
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
from .git_gate import pre_tool_call_decision as git_gate_decision
from .kanban_quality_gate import pre_tool_call_decision as kanban_quality_gate_decision
from .lifecycle import HermesLifecycle
from .mcp_input_validator import mcp_input_validation_decision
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
# ``hermes_cli.plugins.VALID_HOOKS``), each with a real handler. on_session_end
# (fires every turn), on_session_reset (finalize already fired for the old
# session), pre_verify and pre_gateway_dispatch (privileged: unbounded timeout,
# live gateway/session_store objects) have no grāmatr job and are NOT registered.
LIFECYCLE_HOOKS: tuple[str, ...] = (
    "on_session_start",
    "on_session_finalize",
    "on_session_delete",
    "pre_tool_call",
    "post_tool_call",
    "pre_llm_call",
    "post_llm_call",
    "pre_auxiliary_call",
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


def _turn_id(kwargs: dict[str, Any]) -> str | None:
    value = kwargs.get("turn_id")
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


def _platform(kwargs: dict[str, Any]) -> str | None:
    value = kwargs.get("platform")
    return value if isinstance(value, str) and value else None


def _parent_session_id(kwargs: dict[str, Any]) -> str | None:
    value = kwargs.get("parent_session_id")
    return value if isinstance(value, str) and value else None


def _make_session_start_handler(lifecycle: HermesLifecycle) -> HookHandler:
    def _handler(*args: object, **kwargs: Any) -> None:
        session_id = _session_id(kwargs)
        if not session_id:
            return
        platform = kwargs.get("platform")
        try:
            lifecycle.on_session_start(session_id, platform if isinstance(platform, str) else None)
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
            return lifecycle.pre_llm_call(
                _session_id(kwargs),
                prompt,
                _turn_id(kwargs),
                platform=_platform(kwargs),
                parent_session_id=_parent_session_id(kwargs),
            )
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
            lifecycle.post_llm_call(
                session_id, response if isinstance(response, str) else "", _turn_id(kwargs)
            )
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


def _make_pre_auxiliary_call_handler(lifecycle: HermesLifecycle) -> HookHandler:
    """Observer-only: returns ``None`` always and never raises, so it can never
    block or alter the auxiliary call it observes."""

    def _handler(*args: object, **kwargs: Any) -> None:
        try:
            lifecycle.on_auxiliary_call(
                kwargs.get("aux_task"), kwargs.get("session_id"), kwargs.get("turn_id")
            )
        except Exception:  # noqa: BLE001 — fail open
            logger.exception("gramatr compression observer failed", extra={"hook": "pre_auxiliary_call"})

    _handler.__name__ = "gramatr_pre_auxiliary_call"
    return _handler


def _make_session_delete_handler(lifecycle: HermesLifecycle) -> HookHandler:
    def _handler(*args: object, **kwargs: Any) -> None:
        session_id = _session_id(kwargs)
        if not session_id:
            return
        try:
            lifecycle.on_session_delete(session_id, kwargs.get("reason"), kwargs.get("deleted_ids"))
        except Exception:  # noqa: BLE001 — never block Hermes's own delete
            logger.exception("gramatr session end on delete failed", extra={"hook": "on_session_delete"})

    _handler.__name__ = "gramatr_on_session_delete"
    return _handler


_DELEGATE_TASK_TOOL_NAME = "delegate_task"
# #7733 — confirmed live (mcp_input_validator.py's own docstring): Hermes
# registers grāmatr's MCP server as `mcp__gramatr__<tool>`, a plain
# `mcp__<server>__<tool>` namespacing with no plugin-specific second form.
_SAVE_TOOL_NAME = "mcp__gramatr__save"


def _make_pre_tool_call_handler(lifecycle: HermesLifecycle) -> HookHandler:
    """Six independent checks on one hook, each failing open on its own:
    the git gate's ``{"action": "block", "message"}`` on the ``terminal``
    tool; Quality Gate enforcement's block on an under-specified
    ``kanban_create``; a required-field presence block on a grāmatr MCP
    tool (``mcp__gramatr__*``); on ``delegate_task`` (#7677 Unit 3), a
    ``{"action": "modify", "args": {...}}`` forwarding the calling turn's
    cached routed context (Quality Gate criteria included) to the delegated
    child; on ``mcp__gramatr__save`` (#7733), a
    ``{"action": "modify", "args": {...}}`` injecting ``client_session_id``/
    ``session_id`` when the model omitted them; and the cross-project write
    guard's ``{"action": "approve", ...}`` on a ``write_file``/``patch``
    whose target belongs to a different grāmatr project than this
    session's own (#7677 Unit 7). ``None`` for every other tool / when
    nothing fires. Never raises — a
    gate bug must not block every tool (this hook fails closed on a
    raise/timeout in Hermes, `plugins_dispatch.py:
    _HOOK_TIMEOUT_FAIL_CLOSED_HOOKS`; each sub-gate already no-ops on any
    tool it doesn't recognise, by name, and fails open independently so one
    sub-gate's bug can't suppress the next one's check)."""

    def _handler(*args: object, **kwargs: Any) -> dict[str, Any] | None:
        tool_name = kwargs.get("tool_name")
        tool_args = kwargs.get("args")

        if tool_name == _DELEGATE_TASK_TOOL_NAME:
            try:
                session_id = _session_id(kwargs) or kwargs.get("task_id")
                return lifecycle.delegate_task_modify(
                    session_id if isinstance(session_id, str) and session_id else None,
                    tool_args,
                    _turn_id(kwargs),
                )
            except Exception:  # noqa: BLE001 — fail open
                logger.exception("gramatr delegate_task QG forwarding failed", extra={"hook": "pre_tool_call"})
                return None

        if tool_name == _SAVE_TOOL_NAME:
            try:
                session_id = _session_id(kwargs) or kwargs.get("task_id")
                return lifecycle.save_client_session_id_modify(
                    session_id if isinstance(session_id, str) and session_id else None,
                    tool_args,
                    _turn_id(kwargs),
                )
            except Exception:  # noqa: BLE001 — fail open
                logger.exception("gramatr save client_session_id injection failed", extra={"hook": "pre_tool_call"})
                return None

        try:
            decision = git_gate_decision(tool_name, tool_args)
            if decision is not None:
                return decision
        except Exception:  # noqa: BLE001 — fail open
            logger.exception("gramatr git gate failed", extra={"hook": "pre_tool_call"})
        try:
            decision = kanban_quality_gate_decision(tool_name, tool_args)
            if decision is not None:
                return decision
        except Exception:  # noqa: BLE001 — fail open
            logger.exception("gramatr kanban quality gate failed", extra={"hook": "pre_tool_call"})
        try:
            decision = mcp_input_validation_decision(tool_name, tool_args)
            if decision is not None:
                return decision
        except Exception:  # noqa: BLE001 — fail open
            logger.exception("gramatr mcp input validator failed", extra={"hook": "pre_tool_call"})
        try:
            return lifecycle.project_write_decision(_session_id(kwargs), tool_name, tool_args)
        except Exception:  # noqa: BLE001 — fail open
            logger.exception("gramatr project-write-guard failed", extra={"hook": "pre_tool_call"})
            return None

    _handler.__name__ = "gramatr_pre_tool_call"
    return _handler


def _make_post_tool_call_handler(lifecycle: HermesLifecycle) -> HookHandler:
    """Checkpoints a mid-turn successful ``git commit``; ignored/no-op on
    every other tool call. Never raises — an observer hook must never delay
    or disrupt the tool loop (return value is ignored by Hermes either way)."""

    def _handler(*args: object, **kwargs: Any) -> None:
        # Hermes documents both `session_id` and `task_id` on post_tool_call;
        # `task_id` is the only one some hook-signature examples show, so it
        # is the defensive fallback.
        session_id = _session_id(kwargs) or kwargs.get("task_id")
        try:
            lifecycle.post_tool_call(
                session_id if isinstance(session_id, str) and session_id else None,
                kwargs.get("tool_name"),
                kwargs.get("args"),
                kwargs.get("result"),
                _turn_id(kwargs),
            )
        except Exception:  # noqa: BLE001 — fail open
            logger.exception("gramatr git-commit checkpoint failed", extra={"hook": "post_tool_call"})

    _handler.__name__ = "gramatr_post_tool_call"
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
        "on_session_delete": _make_session_delete_handler(lifecycle),
        "pre_tool_call": _make_pre_tool_call_handler(lifecycle),
        "post_tool_call": _make_post_tool_call_handler(lifecycle),
        "pre_auxiliary_call": _make_pre_auxiliary_call_handler(lifecycle),
    }
    for hook_name in LIFECYCLE_HOOKS:
        # Hermes logs a warning for a hook name its version does not know and
        # stores it anyway (on_session_delete is not in VALID_HOOKS at 8f81791),
        # so this does not raise today; one refused hook must still never stop
        # the rest of the plugin loading.
        try:
            ctx.register_hook(hook_name, live[hook_name])
        except Exception:  # noqa: BLE001 — load every other hook
            logger.exception("gramatr hook registration failed", extra={"hook": hook_name})
    register_cli(ctx)

    logger.info("gramatr hermes plugin registered", extra={"hooks": len(LIFECYCLE_HOOKS)})
