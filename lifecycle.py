"""Per-session grāmatr lifecycle for Hermes — session start, per-turn routing,
turn closeout, and session end, all as direct host-side REST calls.

This is the Python counterpart of ``packages/opencode-plugin/src/index.ts``
(gramatr/gramatr#7611): no call here is model-mediated. Hook names and kwargs
are the ones Hermes actually passes at the commit Raven pins
(NousResearch/hermes-agent ``8f81791``):

* ``on_session_start(session_id, model, platform)`` — once per new session.
  ``platform`` also decides whether this session gets project identity
  (``cwd``/``git_remote`` on ``/session/start``) — see
  ``_resolve_project_identity`` (#7677 Unit 2).
* ``pre_llm_call(session_id, turn_id, user_message, is_first_turn, ...)`` —
  once per turn; a returned ``{"context": ...}`` is appended to the message.
* ``post_llm_call(session_id, turn_id, user_message, assistant_response, ...)``
  — once per turn, after the tool loop, with the final response text.
* ``on_session_finalize(session_id, platform, reason)`` — the real session
  boundary. (``on_session_end`` fires at the end of EVERY turn in Hermes, so
  it is not used as a session boundary.)
* ``post_tool_call(session_id, tool_name, args, result, ...)`` — a mid-turn
  ``git-commit`` handoff checkpoint on a successful ``git commit`` (#7677
  Unit 4); every other tool call is a no-op.
* ``project_write_decision(session_id, tool_name, args)`` — an ``approve``
  directive for a ``write_file``/``patch`` whose target belongs to a
  different grāmatr project than this session's own (#7677 Unit 7); every
  other tool call, or one with nothing to compare against, is ``None``.
* ``pre_auxiliary_call(aux_task, session_id, turn_id, ...)`` — observed only for
  ``aux_task == "compression"``; see "Compression rotation" below.

Compression rotation: Hermes compression mints a child session and moves
``agent.session_id`` to it, possibly mid-turn, and no plugin hook carries the
old id. The compression summary is an auxiliary LLM call, and its
``pre_auxiliary_call`` carries the pre-rotation ``session_id`` and the Hermes
``turn_id`` of the turn it runs in — the same ``turn_id`` ``pre_llm_call`` /
``post_llm_call`` carry. That (session, turn) pair is recorded as rotating; when
a hook then arrives for an unknown session id in that same turn, the old
session's grāmatr state is adopted onto the new id instead of starting a new
grāmatr session. Matching on the turn id means a different conversation that
appears at the same time is never linked to the wrong session.
* ``on_session_delete(session_id, reason, profile, deleted_ids?)`` — fired after
  Hermes deletes, prunes or deliberately archives sessions (hermes-agent
  v0.23.5 ``session_retention.emit_session_deleted``). It is the only end
  signal some surfaces give, e.g. the API server's ``DELETE /api/sessions/{id}``
  (#7697), which never fires ``on_session_finalize``.

Sub-agent lineage (#7677 Unit 3): a delegated child is a full ``AIAgent`` with
its own ``session_id``, ``platform="subagent"``, and a ``parent_session_id``
kwarg carrying the PARENT's OWN Hermes ``session_id`` (``delegate_tool.py``:
``parent_session_id=getattr(parent_agent, "session_id", None)``) — the exact
value the parent's own hooks already receive as its ``session_id``. That means
the parent's ``_SessionState`` is already keyed by the value a child's
``parent_session_id`` names, so lineage and classification inheritance are
BOTH pure local-state lookups, never a second network round trip:

* The child's ``/session/start`` carries the PARENT's ``gramatr_session_id``
  (looked up locally) as ``parent_session_id``, so the server can link them
  (subject to its own same-principal check).
* Per Brian's 2026-12-02 cost ruling, a ``platform="subagent"`` turn does
  **not** call ``/route`` at all — it reuses the parent's last cached routed
  context (``_SessionState.last_route_context``) and skips the Tier 1
  contract + handoff restatement entirely (AC 3.4). No cached parent context
  means no context to inject, not a fallback route call.

Identifiers: the Hermes ``session_id`` is this client's own session id (sent as
``client_session_id``, and as ``session_id`` to ``/session/start`` and
``/session/end``, which key the ``sessions`` row on it). ``/session/start``
returns ``gramatr_session_id`` — the canonical grāmatr session — which every
per-turn call carries as ``session_id`` so all turns land in one real session.
The ``turn_id`` used for the closeout is grāmatr's (from ``/route``), not
Hermes's own.

Everything fails open: a grāmatr outage never blocks or fails a Hermes turn.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
import urllib.parse
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from .client import RouteClient, RouteClientError, post_json, resolve_pinned_project_id
from .git_commit_checkpoint import post_tool_call_checkpoint_decision
from .project_write_guard import pre_tool_call_decision as project_write_decision

logger = logging.getLogger("gramatr.hermes.lifecycle")

CLIENT_TYPE = "hermes"

# Bounded so a long-running gateway whose sessions never finalize cannot grow
# this map without limit; the oldest session's state is evicted first.
_MAX_TRACKED_SESSIONS = 1024

# The only Hermes ``platform`` value this plugin treats as a real user
# workspace (#7677 Unit 2). A gateway session's `platform` is the surface it
# arrived on (e.g. "slack", "telegram", "discord") and its process cwd is the
# gateway daemon's own directory, not a user's — sending it would mis-resolve
# project identity server-side. Hermes's own `platform` set grows over time
# (epic #7677 risk 1), so this stays an allow-list of one rather than a
# deny-list that silently starts trusting an unknown future value.
_CLI_PLATFORM = "cli"

# `git remote get-url origin` runs on the on_session_start hook's own thread
# (not `pre_tool_call`, so Hermes does not fail the session closed on a slow
# or raised handler here — Principle 2 of #7677 only constrains
# `pre_tool_call`). Still bounded short: a hung `git` process must never wedge
# session start.
_GIT_REMOTE_TIMEOUT_SECONDS = 2.0


def _resolve_project_identity(platform: str | None) -> tuple[str | None, str | None]:
    """``(cwd, git_remote)`` to send on ``/session/start`` for this platform.

    Gateway sessions (any ``platform`` other than ``"cli"``) get ``(None,
    None)`` — see ``_CLI_PLATFORM``'s doc comment. Every failure here (no
    cwd, not a git work tree, no ``git`` binary, a slow `git`) degrades to a
    missing field rather than raising; a session must always be able to
    start without project identity.
    """
    if platform != _CLI_PLATFORM:
        return None, None
    try:
        cwd = os.getcwd()
    except OSError:
        return None, None
    return cwd, _git_remote_origin(cwd)


def _git_remote_origin(cwd: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=_GIT_REMOTE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    remote = result.stdout.strip()
    return remote or None

# Pending compression rotations: bounded in count and age. A marker only ever
# matches its own Hermes turn, so a stale one is inert; the age bound only
# limits how long it defers an eager on_session_start.
_MAX_PENDING_ROTATIONS = 256
_ROTATION_TTL_SECONDS = 15 * 60
COMPRESSION_AUX_TASK = "compression"

# on_session_delete reasons (hermes-agent v0.23.5) that mean the session is gone.
# A targeted verb ends every id it names; a housekeeping sweep ends only sessions
# this process is tracking (the rest are old, already-ended sessions, and a large
# prune must not turn into thousands of requests). "profile_repair" is absent on
# purpose: the session moved to another profile's store and lives on there.
# Unknown future reasons end nothing.
SESSION_DELETE_TARGETED_REASONS = frozenset({"delete", "archive"})
SESSION_DELETE_SWEEP_REASONS = frozenset({"prune", "empty_sweep"})

PostFn = Callable[[str, dict[str, Any]], "dict[str, Any] | None"]
RunInBackground = Callable[[Callable[[], None]], None]

_executor: ThreadPoolExecutor | None = None
_executor_lock = threading.Lock()


def _run_in_background(fn: Callable[[], None]) -> None:
    """Run ``fn`` off the hook's thread — post_llm_call sits on Hermes's
    response-finalization path, so the closeout must not delay the reply."""
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="gramatr-closeout")
    _executor.submit(fn)


def _default_post(path: str, body: dict[str, Any]) -> dict[str, Any] | None:
    return post_json(path, body)


#: Hermes's ``platform`` value for a delegated child (``delegate_tool.py``:
#: ``platform="subagent"``). The one value this lifecycle special-cases.
SUBAGENT_PLATFORM = "subagent"

# Hermes documents `delegate_task`'s `context` as up to 32,000 chars
# (`agent/subagent_lifecycle.py:223-224`, #7677 Unit 3).
_DELEGATE_TASK_CONTEXT_MAX_CHARS = 32_000


@dataclass
class _SessionState:
    # The Hermes session id the grāmatr session was started with. It stays the
    # client_session_id across compression rotations: /session/start and
    # /session/end key the sessions row on it.
    client_session_id: str
    gramatr_session_id: str | None = None
    project_id: str | None = None
    handoff: str | None = None
    context_delivered: bool = False
    turn_id: str | None = None
    # #7677 Unit 3 — set from on_session_start/pre_llm_call's own `platform`
    # kwarg; drives the lighter subagent first-turn path (AC 3.4).
    platform: str | None = None
    # #7677 Unit 3 — the last successful /route call's rendered context for
    # THIS session (parent or not). A delegated child with no /route call of
    # its own reads its PARENT's copy via `parent_session_id`; a
    # `delegate_task` modify forwards it too. Never the Tier 1 contract or
    # handoff — only what pre_llm_call's own routing actually returned.
    last_route_context: str | None = None
    # The local filesystem cwd resolved at session start (#7677 Unit 2's
    # `_resolve_project_identity`, `platform == "cli"` only) — kept for
    # Unit 7's project-write-guard, which compares against it, not the
    # ephemeral value `_ensure_started` already discards after building the
    # `/session/start` body.
    cwd: str | None = None


def _non_empty_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


class HermesLifecycle:
    """Owns per-session state and implements each lifecycle hook's behavior.

    ``post``, ``route_client_factory`` and ``run_in_background`` are seams for
    tests; production uses the stdlib client and a small thread pool.
    """

    def __init__(
        self,
        *,
        session_start_context: str,
        client_version: str | None = None,
        post: PostFn = _default_post,
        route_client_factory: Callable[[], RouteClient] = RouteClient,
        run_in_background: RunInBackground | None = None,
    ) -> None:
        self._session_start_context = session_start_context
        self._client_version = client_version
        self._post = post
        self._route_client_factory = route_client_factory
        # Resolved at call time so the module-level runner stays patchable.
        self._run_in_background = run_in_background or (lambda fn: _run_in_background(fn))
        self._sessions: OrderedDict[str, _SessionState] = OrderedDict()
        # (pre-rotation Hermes session id, Hermes turn id) -> monotonic time seen.
        self._rotations: OrderedDict[tuple[str, str], float] = OrderedDict()
        # on_session_start platforms held while that start was deferred.
        self._deferred_platforms: OrderedDict[str, str | None] = OrderedDict()
        self._lock = threading.Lock()
        self._clock: Callable[[], float] = time.monotonic

    # ── session state ──────────────────────────────────────────────────────

    def _get(self, session_id: str) -> _SessionState | None:
        with self._lock:
            return self._sessions.get(session_id)

    def _expire_rotations_locked(self) -> None:
        cutoff = self._clock() - _ROTATION_TTL_SECONDS
        for key, seen in list(self._rotations.items()):
            if seen < cutoff:
                del self._rotations[key]

    def _resolve(self, session_id: str, turn_id: str | None) -> _SessionState | None:
        """The state for ``session_id``, adopting a rotated session's state when
        ``session_id`` is new and a compression in the same Hermes turn rotated
        a tracked session onto it."""
        with self._lock:
            existing = self._sessions.get(session_id)
            if existing is not None or not turn_id:
                return existing
            self._expire_rotations_locked()
            for old_id, rotation_turn in list(self._rotations):
                if rotation_turn != turn_id or old_id == session_id:
                    continue
                state = self._sessions.pop(old_id, None)
                if state is None:
                    continue
                for key in [k for k in self._rotations if k[0] == old_id]:
                    del self._rotations[key]
                self._sessions[session_id] = state
                self._sessions.move_to_end(session_id)
                logger.info(
                    "gramatr session carried across a Hermes compression rotation",
                    extra={"old_session_id": old_id, "new_session_id": session_id},
                )
                return state
            return None

    def _rotation_pending(self) -> bool:
        with self._lock:
            self._expire_rotations_locked()
            return bool(self._rotations)

    def _ensure_started(
        self,
        session_id: str,
        turn_id: str | None = None,
        *,
        platform: str | None = None,
        parent_session_id: str | None = None,
    ) -> _SessionState:
        """Start the grāmatr session for ``session_id`` once.

        A failed start is cached as a state with no grāmatr ids, so an outage
        costs one start attempt per session, not one per turn; per-turn calls
        then fall back to ``client_session_id`` correlation alone. ``platform``
        is only ever known on the real ``on_session_start`` call (#7677 Unit 2);
        the lazy-start fallback from ``pre_llm_call`` has none, so it starts
        with no cwd/git_remote rather than guessing — unless that
        ``on_session_start`` was deferred by a pending compression rotation,
        whose platform is used if the id turns out not to be a rotation child. ``GRAMATR_PROJECT_ID``
        (fast-follow to Unit 2), when set, is sent regardless of platform or
        lazy-start — it is an operator-level pin for sessions with no cwd to
        derive a project from at all (headless agent accounts), not a
        platform-conditioned signal.

        ``parent_session_id`` (#7677 Unit 3) is the HERMES id of a delegated
        child's parent — resolved here to the parent's own cached
        ``gramatr_session_id`` (a pure local lookup) and sent on
        ``/session/start`` so the server can link the two sessions, subject to
        its own same-principal check. A parent not found locally (never
        started, or evicted) simply sends no lineage — never a guess.
        """
        existing = self._resolve(session_id, turn_id)
        with self._lock:
            deferred_platform = self._deferred_platforms.pop(session_id, None)
        if existing is not None:
            return existing
        cwd, git_remote = _resolve_project_identity(platform or deferred_platform)
        body: dict[str, Any] = {
            "session_id": session_id,
            "client_session_id": session_id,
            "client_type": CLIENT_TYPE,
        }
        if cwd:
            body["cwd"] = cwd
        if git_remote:
            body["git_remote"] = git_remote
        pinned_project_id = resolve_pinned_project_id()
        if pinned_project_id:
            body["project_id"] = pinned_project_id
        if parent_session_id:
            parent_state = self._get(parent_session_id)
            if parent_state is not None and parent_state.gramatr_session_id:
                body["parent_session_id"] = parent_state.gramatr_session_id
        result = self._post("/api/v1/session/start", body) or {}
        handoff = result.get("last_handoff")
        state = _SessionState(
            client_session_id=session_id,
            gramatr_session_id=_non_empty_str(result.get("gramatr_session_id"))
            or _non_empty_str(result.get("session_id")),
            project_id=_non_empty_str(result.get("project_id")),
            handoff=_non_empty_str(handoff.get("formatted")) if isinstance(handoff, dict) else None,
            platform=platform,
            cwd=cwd,
        )
        with self._lock:
            # A concurrent caller may have started it first; keep theirs.
            current = self._sessions.setdefault(session_id, state)
            self._sessions.move_to_end(session_id)
            while len(self._sessions) > _MAX_TRACKED_SESSIONS:
                self._sessions.popitem(last=False)
        return current

    # ── hooks ──────────────────────────────────────────────────────────────

    def on_session_start(self, session_id: str, platform: str | None = None) -> None:
        # The eager start is only an optimization (pre_llm_call starts lazily),
        # and this hook carries no turn id. While a compression rotation is
        # pending, an unknown id may be its child: leave it to pre_llm_call,
        # which can match the turn and adopt instead of starting a new session.
        # The platform is kept so a deferred id that turns out to be a genuinely
        # new session still starts with its project identity (#7677 Unit 2).
        if self._get(session_id) is None and self._rotation_pending():
            with self._lock:
                self._deferred_platforms[session_id] = platform
                self._deferred_platforms.move_to_end(session_id)
                while len(self._deferred_platforms) > _MAX_PENDING_ROTATIONS:
                    self._deferred_platforms.popitem(last=False)
            return
        self._ensure_started(session_id, platform=platform)

    def on_auxiliary_call(self, aux_task: object, session_id: object, turn_id: object) -> None:
        """Record a compression about to run in ``turn_id`` of ``session_id``.

        Observer-only and I/O-free: Hermes runs this on the compression path.
        Out-of-turn compressions (manual ``/compress``) carry no session id and
        are ignored.
        """
        if aux_task != COMPRESSION_AUX_TASK:
            return
        sid = _non_empty_str(session_id)
        tid = _non_empty_str(turn_id)
        if sid is None or tid is None:
            return
        with self._lock:
            key = (sid, tid)
            self._rotations[key] = self._clock()
            self._rotations.move_to_end(key)
            while len(self._rotations) > _MAX_PENDING_ROTATIONS:
                self._rotations.popitem(last=False)

    def pre_llm_call(
        self,
        session_id: str | None,
        prompt: str,
        turn_id: str | None = None,
        *,
        platform: str | None = None,
        parent_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Route the turn and return the context to append to the message.

        The first turn of a session also carries the Tier 1 contract and the
        previous session's handoff — folded into the same returned context, the
        way OpenCode folds session start into its first ``prompt`` hook.
        Raises :class:`RouteClientError` when there is no credential, or when
        the route fails on a turn with nothing else to deliver; on a first turn
        the session-start context is returned even if the route fails.

        A ``platform=="subagent"`` turn (#7677 Unit 3) takes neither path: no
        Tier 1 / handoff (AC 3.4) and no ``/route`` call at all (Brian's
        2026-12-02 cost ruling — children inherit the parent's classification
        rather than each firing their own). It returns the parent's last
        cached routed context, purely from local state, or ``{}`` when the
        parent has none cached.
        """
        if session_id and platform == SUBAGENT_PLATFORM:
            return self._pre_llm_call_subagent(session_id, parent_session_id)

        client = self._route_client_factory()
        if not client.has_token:
            raise RouteClientError("no GRAMATR_API_KEY / GRAMATR_TOKEN set")

        sections: list[str] = []
        state: _SessionState | None = None
        if session_id:
            state = self._ensure_started(session_id, turn_id, platform=platform)
            with self._lock:
                first = not state.context_delivered
                state.context_delivered = True
            if first:
                sections.append(self._session_start_context)
                if state.handoff:
                    sections.append(state.handoff)

        try:
            packet = client.route(
                prompt,
                session_id=state.gramatr_session_id if state else None,
                project_id=state.project_id if state else None,
                client_session_id=state.client_session_id if state else session_id,
                client_version=self._client_version,
            )
        except Exception:  # noqa: BLE001 — any route failure; caller logs it
            if sections:
                # Session-start context is still worth delivering; surface the
                # route failure only through the logs.
                logger.debug("gramatr route failed on a session's first turn")
                return {"context": "\n\n".join(sections)}
            raise

        hook_output = packet.get("hookSpecificOutput")
        routed_context: str | None = None
        if isinstance(hook_output, dict):
            routed = hook_output.get("additionalContext")
            if isinstance(routed, str) and routed.strip():
                routed_context = routed

        if state is not None:
            turn_id = _non_empty_str(packet.get("turn_id"))
            with self._lock:
                if turn_id:
                    state.turn_id = turn_id
                # Cached for a future delegated child (#7677 Unit 3) — the
                # parent's own context, never the Tier 1 contract/handoff.
                if routed_context:
                    state.last_route_context = routed_context

        if routed_context:
            sections.append(routed_context)
        return {"context": "\n\n".join(sections)} if sections else {}

    def _pre_llm_call_subagent(
        self, session_id: str, parent_session_id: str | None
    ) -> dict[str, Any]:
        """Lighter subagent first-turn path (#7677 Unit 3, AC 3.4): no Tier 1
        contract, no handoff, no ``/route`` call — the parent's own last
        cached routed context, purely from local state."""
        self._ensure_started(session_id, platform=SUBAGENT_PLATFORM, parent_session_id=parent_session_id)
        if not parent_session_id:
            return {}
        parent_state = self._get(parent_session_id)
        if parent_state is None or not parent_state.last_route_context:
            return {}
        return {"context": parent_state.last_route_context}

    def delegate_task_modify(
        self, session_id: str | None, args: object, turn_id: str | None = None
    ) -> dict[str, Any] | None:
        """``pre_tool_call`` ``modify`` for the ``delegate_task`` tool (#7677
        Unit 3): appends the CALLING (parent) turn's last cached routed
        context — which is what the Quality Gate criteria that turn received
        are rendered into — to the tool's own ``context`` argument.

        Pure local-state read, no network call (Principle 2: nothing on
        ``pre_tool_call`` may make one). Forwards the WHOLE cached per-turn
        packet rather than attempting to isolate just a Quality-Gate
        sub-section: the REST ``/route`` envelope this plugin uses
        (``hook_response: true``, required for today's context-injection
        mechanism) carries no separate structured ``quality_gate_criteria``
        field — only the fully-rendered prose Claude Code's own hook consumes
        the same way. Extracting just that sub-section would mean parsing
        server-rendered prose against no stable boundary marker, which is a
        guess this plugin will not make silently; forwarding the whole cached
        context is a strict superset, never a loss.

        ``turn_id`` (#7740): resolved via ``_resolve`` rather than ``_get`` so
        a call arriving right after a mid-turn compression rotation, before
        the next ``post_llm_call``/``post_tool_call`` adopts the rotated
        state, still finds it instead of silently returning ``None``.

        Returns ``None`` (a no-op ``modify``, never ``action: approve`` /
        ``block``) when there's no session, no cached context, or ``args``
        isn't a dict — a missing/malformed call is observed, never guessed at.
        """
        if not session_id or not isinstance(args, dict):
            return None
        state = self._resolve(session_id, turn_id)
        if state is None or not state.last_route_context:
            return None
        forwarded = state.last_route_context
        original = args.get("context")
        original_text = original if isinstance(original, str) else ""
        separator = (
            "\n\n---\n[grāmatr] Forwarded from the parent turn's last routed "
            "context (includes this turn's Quality Gate criteria):\n"
        )
        if original_text:
            combined = original_text + separator + forwarded
        else:
            combined = separator.lstrip("\n") + forwarded
        if len(combined) > _DELEGATE_TASK_CONTEXT_MAX_CHARS:
            # The caller's OWN authored context is never truncated — only the
            # forwarded tail, down to whatever budget remains.
            prefix = original_text + separator if original_text else separator.lstrip("\n")
            budget = max(0, _DELEGATE_TASK_CONTEXT_MAX_CHARS - len(prefix))
            combined = prefix + forwarded[:budget]
        return {"action": "modify", "args": {"context": combined}}

    def save_client_session_id_modify(
        self, session_id: str | None, args: object, turn_id: str | None = None
    ) -> dict[str, Any] | None:
        """``pre_tool_call`` ``modify`` for ``mcp__gramatr__save`` (#7733):
        injects this session's own ``client_session_id`` and
        ``gramatr_session_id`` (as the tool's ``session_id`` argument) when
        the model omitted them.

        Same root cause and same fix shape as the one already shipped for
        the Claude Code plugin's stdio proxy (#7737): a model calling
        ``save`` directly over MCP has no way to know its own
        ``client_session_id``, so the saved handoff could never become a
        recovery candidate at the next session's start
        (``findRecoverableClientSession`` hard-requires a non-empty value).
        This is pure local-state read, no network call (Principle 2, same
        as ``delegate_task_modify`` above).

        Deliberately ``save`` ONLY — never ``restore``. #7737's own history
        (three independent reviews on the Claude Code side) found that
        injecting into ``restore`` too moves it into the server's
        mandatory-pair enforcement, and that enforced lookup does NOT fall
        back to project-latest for a handoff saved without a
        ``client_session_id`` — which is every handoff saved before this
        fix, by definition. Doing the same here would make those
        permanently unrecoverable via `restore`, a worse regression than
        the one being fixed. Do not extend this to ``restore`` without
        redesigning that fallback server-side first (tracked at #7734).

        ``turn_id`` (#7740): resolved via ``_resolve`` rather than ``_get``,
        same rationale as ``delegate_task_modify`` — an explicit ``save`` is
        most likely in exactly the long sessions where a mid-turn
        compression rotation may have just happened.

        Returns ``None`` (a no-op ``modify``) when there's no session, no
        tracked state, or ``args`` isn't a dict — a missing/malformed call
        is observed, never guessed at. Never overrides a value the model
        already supplied.
        """
        if not session_id or not isinstance(args, dict):
            return None
        state = self._resolve(session_id, turn_id)
        if state is None:
            return None
        modified: dict[str, Any] = {}
        if _non_empty_str(args.get("client_session_id")) is None and state.client_session_id:
            modified["client_session_id"] = state.client_session_id
        if _non_empty_str(args.get("session_id")) is None and state.gramatr_session_id:
            modified["session_id"] = state.gramatr_session_id
        if not modified:
            return None
        return {"action": "modify", "args": modified}

    def post_llm_call(self, session_id: str, response: str, hermes_turn_id: str | None = None) -> None:
        """Fire the five closeout calls for the turn that just finished."""
        state = self._resolve(session_id, hermes_turn_id)
        if state is None:
            return
        with self._lock:
            turn_id = state.turn_id
            state.turn_id = None
            # The turn ended on this id: a compression that did not rotate it
            # leaves nothing to adopt.
            for key in [k for k in self._rotations if k[0] == session_id]:
                del self._rotations[key]
        gramatr_sid = state.gramatr_session_id
        project_id = state.project_id
        client_sid = state.client_session_id

        def closeout() -> None:
            correlation = {"client_type": CLIENT_TYPE, "client_session_id": client_sid}
            scoped = {**correlation, **({"session_id": gramatr_sid} if gramatr_sid else {})}
            if turn_id and response:
                self._post(
                    f"/api/v1/turns/{urllib.parse.quote(turn_id, safe='')}/response",
                    {
                        "response": response,
                        "response_format": "raw",
                        **({"session_id": gramatr_sid} if gramatr_sid else {}),
                    },
                )
            self._post(
                "/api/v1/turn-feedback",
                {**scoped, **({"turn_id": turn_id} if turn_id else {})},
            )
            # These two record against a session id and 400 without one; the
            # Hermes id is the fallback when the grāmatr session never started.
            auto_sid = gramatr_sid or client_sid
            self._post(
                "/api/v1/classification/feedback/auto",
                {"session_id": auto_sid, "client_type": CLIENT_TYPE},
            )
            self._post(
                "/api/v1/reflection/auto",
                {
                    "session_id": auto_sid,
                    "client_type": CLIENT_TYPE,
                    **({"turn_id": turn_id} if turn_id else {}),
                },
            )
            self._post(
                "/api/v1/auto-save-handoff",
                {
                    **scoped,
                    "reason": "turn-closeout",
                    **({"project_id": project_id} if project_id else {}),
                },
            )

        self._run_in_background(closeout)

    def on_session_delete(self, session_id: str, reason: object, deleted_ids: object = None) -> list[str]:
        """End the grāmatr session of every session Hermes removed for good.

        Returns the Hermes session ids being ended. The calls run off the hook's
        thread: Hermes fires this right after the delete commits, and a bulk
        delete must not wait on grāmatr.
        """
        if reason in SESSION_DELETE_TARGETED_REASONS:
            targeted = True
        elif reason in SESSION_DELETE_SWEEP_REASONS:
            targeted = False
        else:
            return []
        ids = [session_id]
        if isinstance(deleted_ids, (list, tuple)):
            ids.extend(sid for sid in deleted_ids if isinstance(sid, str) and sid)
        ids = list(dict.fromkeys(ids))
        with self._lock:
            tracked = {sid: self._sessions[sid] for sid in ids if sid in self._sessions}
        # After a compression rotation the child's state carries the parent's
        # client_session_id, so ending the child already closes the parent's
        # sessions row; an archived lineage naming both must not end it twice.
        covered = {state.client_session_id for sid, state in tracked.items() if sid != state.client_session_id}
        to_end = [sid for sid in ids if sid in tracked or (targeted and sid not in covered)]
        if to_end:

            def end_all() -> None:
                for sid in to_end:
                    try:
                        self.on_session_finalize(sid)
                    except Exception:  # noqa: BLE001 — one failure must not skip the rest
                        logger.exception("gramatr session end after delete failed")

            self._run_in_background(end_all)
        return to_end

    def on_session_finalize(self, session_id: str) -> None:
        """Save the final handoff and close the session row."""
        with self._lock:
            state = self._sessions.pop(session_id, None)
        client_sid = state.client_session_id if state is not None else session_id
        handoff_body: dict[str, Any] = {
            "reason": "session-end",
            "client_type": CLIENT_TYPE,
            "client_session_id": client_sid,
        }
        if state is not None and state.gramatr_session_id:
            handoff_body["session_id"] = state.gramatr_session_id
        if state is not None and state.project_id:
            handoff_body["project_id"] = state.project_id
        self._post("/api/v1/auto-save-handoff", handoff_body)
        self._post(
            "/api/v1/session/end",
            {"session_id": client_sid, "client_session_id": client_sid, "client_type": CLIENT_TYPE},
        )

    def post_tool_call(
        self,
        session_id: str | None,
        tool_name: object,
        args: object,
        result: object,
        hermes_turn_id: str | None = None,
    ) -> None:
        """Checkpoint a mid-turn ``git commit`` before that turn's own closeout
        (#7677 Unit 4) — fires a background ``reason: git-commit`` handoff save.

        A no-op when the session hasn't started yet (nothing to checkpoint
        against) or the call wasn't a successful ``git commit``; never raises.
        """
        if not session_id or not post_tool_call_checkpoint_decision(tool_name, args, result):
            return
        state = self._resolve(session_id, hermes_turn_id)
        if state is None:
            return
        gramatr_sid = state.gramatr_session_id
        project_id = state.project_id
        client_sid = state.client_session_id

        def checkpoint() -> None:
            self._post(
                "/api/v1/auto-save-handoff",
                {
                    "reason": "git-commit",
                    "client_type": CLIENT_TYPE,
                    "client_session_id": client_sid,
                    **({"session_id": gramatr_sid} if gramatr_sid else {}),
                    **({"project_id": project_id} if project_id else {}),
                },
            )

        self._run_in_background(checkpoint)

    def project_write_decision(
        self, session_id: str | None, tool_name: object, args: object
    ) -> dict[str, str] | None:
        """``pre_tool_call`` cross-project write guard (#7677 Unit 7).

        Compares a ``write_file``/``patch`` target against this session's
        own project identity — the ``GRAMATR_PROJECT_ID`` pin, or (when
        unset) the session's own ``cwd`` resolved at session start — and
        returns an ``approve`` directive on disagreement. ``None`` (allow)
        when the session hasn't started yet, the tool isn't one of the two
        guarded ones, or either side's identity is unresolvable; see
        :mod:`gramatr_plugin.project_write_guard` for the full resolution
        order.
        """
        state = self._get(session_id) if session_id else None
        cwd = state.cwd if state is not None else None
        return project_write_decision(
            tool_name,
            args,
            cwd=cwd,
            pinned_project_id=resolve_pinned_project_id() or None,
        )
