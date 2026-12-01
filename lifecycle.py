"""Per-session grāmatr lifecycle for Hermes — session start, per-turn routing,
turn closeout, and session end, all as direct host-side REST calls.

This is the Python counterpart of ``packages/opencode-plugin/src/index.ts``
(gramatr/gramatr#7611): no call here is model-mediated. Hook names and kwargs
are the ones Hermes actually passes at the commit Raven pins
(NousResearch/hermes-agent ``8f81791``):

* ``on_session_start(session_id, model, platform)`` — once per new session.
* ``pre_llm_call(session_id, turn_id, user_message, is_first_turn, ...)`` —
  once per turn; a returned ``{"context": ...}`` is appended to the message.
* ``post_llm_call(session_id, turn_id, user_message, assistant_response, ...)``
  — once per turn, after the tool loop, with the final response text.
* ``on_session_finalize(session_id, platform, reason)`` — the real session
  boundary. (``on_session_end`` fires at the end of EVERY turn in Hermes, so
  it is not used as a session boundary.)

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
import threading
import urllib.parse
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from .client import RouteClient, RouteClientError, post_json

logger = logging.getLogger("gramatr.hermes.lifecycle")

CLIENT_TYPE = "hermes"

# Bounded so a long-running gateway whose sessions never finalize cannot grow
# this map without limit; the oldest session's state is evicted first.
_MAX_TRACKED_SESSIONS = 1024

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


@dataclass
class _SessionState:
    gramatr_session_id: str | None = None
    project_id: str | None = None
    handoff: str | None = None
    context_delivered: bool = False
    turn_id: str | None = None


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
        self._lock = threading.Lock()

    # ── session state ──────────────────────────────────────────────────────

    def _get(self, session_id: str) -> _SessionState | None:
        with self._lock:
            return self._sessions.get(session_id)

    def _ensure_started(self, session_id: str) -> _SessionState:
        """Start the grāmatr session for ``session_id`` once.

        A failed start is cached as a state with no grāmatr ids, so an outage
        costs one start attempt per session, not one per turn; per-turn calls
        then fall back to ``client_session_id`` correlation alone.
        """
        existing = self._get(session_id)
        if existing is not None:
            return existing
        result = self._post(
            "/api/v1/session/start",
            {
                "session_id": session_id,
                "client_session_id": session_id,
                "client_type": CLIENT_TYPE,
            },
        ) or {}
        handoff = result.get("last_handoff")
        state = _SessionState(
            gramatr_session_id=_non_empty_str(result.get("gramatr_session_id"))
            or _non_empty_str(result.get("session_id")),
            project_id=_non_empty_str(result.get("project_id")),
            handoff=_non_empty_str(handoff.get("formatted")) if isinstance(handoff, dict) else None,
        )
        with self._lock:
            # A concurrent caller may have started it first; keep theirs.
            current = self._sessions.setdefault(session_id, state)
            self._sessions.move_to_end(session_id)
            while len(self._sessions) > _MAX_TRACKED_SESSIONS:
                self._sessions.popitem(last=False)
        return current

    # ── hooks ──────────────────────────────────────────────────────────────

    def on_session_start(self, session_id: str) -> None:
        self._ensure_started(session_id)

    def pre_llm_call(self, session_id: str | None, prompt: str) -> dict[str, Any]:
        """Route the turn and return the context to append to the message.

        The first turn of a session also carries the Tier 1 contract and the
        previous session's handoff — folded into the same returned context, the
        way OpenCode folds session start into its first ``prompt`` hook.
        Raises :class:`RouteClientError` when there is no credential, or when
        the route fails on a turn with nothing else to deliver; on a first turn
        the session-start context is returned even if the route fails.
        """
        client = self._route_client_factory()
        if not client.has_token:
            raise RouteClientError("no GRAMATR_API_KEY / GRAMATR_TOKEN set")

        sections: list[str] = []
        state: _SessionState | None = None
        if session_id:
            state = self._ensure_started(session_id)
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
                client_session_id=session_id,
                client_version=self._client_version,
            )
        except Exception:  # noqa: BLE001 — any route failure; caller logs it
            if sections:
                # Session-start context is still worth delivering; surface the
                # route failure only through the logs.
                logger.debug("gramatr route failed on a session's first turn")
                return {"context": "\n\n".join(sections)}
            raise

        if state is not None:
            turn_id = _non_empty_str(packet.get("turn_id"))
            if turn_id:
                with self._lock:
                    state.turn_id = turn_id

        hook_output = packet.get("hookSpecificOutput")
        if isinstance(hook_output, dict):
            routed = hook_output.get("additionalContext")
            if isinstance(routed, str) and routed.strip():
                sections.append(routed)
        return {"context": "\n\n".join(sections)} if sections else {}

    def post_llm_call(self, session_id: str, response: str) -> None:
        """Fire the five closeout calls for the turn that just finished."""
        state = self._get(session_id)
        if state is None:
            return
        with self._lock:
            turn_id = state.turn_id
            state.turn_id = None
        gramatr_sid = state.gramatr_session_id
        project_id = state.project_id

        def closeout() -> None:
            correlation = {"client_type": CLIENT_TYPE, "client_session_id": session_id}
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
            auto_sid = gramatr_sid or session_id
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

    def on_session_finalize(self, session_id: str) -> None:
        """Save the final handoff and close the session row."""
        with self._lock:
            state = self._sessions.pop(session_id, None)
        handoff_body: dict[str, Any] = {
            "reason": "session-end",
            "client_type": CLIENT_TYPE,
            "client_session_id": session_id,
        }
        if state is not None and state.gramatr_session_id:
            handoff_body["session_id"] = state.gramatr_session_id
        if state is not None and state.project_id:
            handoff_body["project_id"] = state.project_id
        self._post("/api/v1/auto-save-handoff", handoff_body)
        self._post(
            "/api/v1/session/end",
            {"session_id": session_id, "client_session_id": session_id, "client_type": CLIENT_TYPE},
        )
