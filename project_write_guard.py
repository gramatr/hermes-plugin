"""Cross-project write guard for Hermes's ``pre_tool_call`` hook.

Python port of ``packages/mcp/src/hooks/project-write-guard.ts`` (#6889) /
``packages/opencode-plugin/src/project-write-guard.ts`` (#7559), applied to
Hermes's file-writing tools (#7677 Unit 7). Defends against a session rooted
in one grāmatr project being asked to write a DIFFERENT project's files on
disk while the session itself stays rooted elsewhere.

**Tool names and path arg key — verified, not guessed**, against
NousResearch/hermes-agent's own ``tools/file_tools.py`` at the commit this
plugin pins (``8f81791``):

* ``write_file`` — ``WRITE_FILE_SCHEMA`` (``path``, ``content``, both
  required).
* ``patch`` — ``PATCH_SCHEMA`` (``path``, ``old_string``, ``new_string``,
  all required) in the universal "replace" mode. An OpenAI-family-only V4A
  layer (``mode="patch"``) carries a multi-file ``patch`` text blob instead
  of a single ``path`` arg — this guard does not parse that blob (rare,
  provider-gated, and parsing a multi-file diff to extract every target
  path is out of scope here); a V4A-mode call with no top-level ``path``
  simply has nothing to compare and is allowed through unchecked. Call this
  out if V4A patch mode turns out to be in wider use than the schema
  comment suggests (LIVE-ONLY finding).

**Hermes-native fit Claude Code lacks**: ``pre_tool_call`` returning
``{"action": "approve", "message", "rule_key"}`` raises Hermes's own
human-approval card — denial, timeout, or gate error fails closed
(``hooks.md``). Unlike the OpenCode port (which has no "ask" primitive and
falls back to a hard deny), this is the real Claude-Code-equivalent
behavior: an intentional cross-project write is a legitimate, approvable
action, not an outright block.

**Own project identity, two sources** (#7677 Unit 2 dependency):

1. ``GRAMATR_PROJECT_ID`` (the operator pin, Unit 2's fast-follow) — wins
   when set, the same way it already wins in ``/session/start``'s body.
2. Otherwise, the session's own ``cwd`` (captured once at ``on_session_start``
   for ``platform == "cli"`` sessions, Unit 2) walked upward to the nearest
   ``.gramatr/project.json`` — the exact mechanism
   ``project-write-guard.ts``/the OpenCode port already use, so a repo
   that has been set up for grāmatr (by any client) is recognized the same
   way here.

No project identity resolves for this session (no pin, no cwd, or no
``.gramatr/`` ancestor) → nothing to compare against → allow. No project
identity resolves for the TARGET path (a brand-new directory, a scratch
path) → nothing to disagree with → allow. Every failure here degrades to
allow, matching every other gate in this plugin and the TS/OpenCode
sources this ports.
"""

from __future__ import annotations

import json
import os

GRAMATR_DIR = ".gramatr"

# Verified against NousResearch/hermes-agent tools/file_tools.py at 8f81791
# (registry.register(name="write_file", ...), registry.register(name="patch",
# ...)) — see this module's docstring. Both schemas' path arg is "path".
_GUARDED_TOOLS: frozenset[str] = frozenset({"write_file", "patch"})
_PATH_ARG_KEY = "path"

RULE_KEY = "project-write-guard"


def find_project_root(start_dir: str) -> str:
    """Walk upward from ``start_dir`` to the nearest ancestor containing a
    ``.gramatr/`` directory. Returns ``start_dir`` unchanged when no ancestor
    has one (hit the filesystem root)."""
    directory = start_dir
    while True:
        if os.path.isdir(os.path.join(directory, GRAMATR_DIR)):
            return directory
        parent = os.path.dirname(directory)
        if parent == directory:
            return start_dir
        directory = parent


def resolve_local_project_identity(start_dir: str) -> str | None:
    """The project identity (``project_id``, falling back to ``slug``) the
    nearest ``.gramatr/project.json`` ancestor of ``start_dir`` names, or
    ``None`` when there is none, it is unreadable, or malformed.

    Reads the current nested shape (``{"project": {"project_id", "slug"}}``)
    and the pre-nested legacy flat shape (``{"project_id", "slug"}``), same
    as the TS ports' ``resolveProjectIdentity``.
    """
    root = find_project_root(start_dir)
    core_path = os.path.join(root, GRAMATR_DIR, "project.json")
    try:
        with open(core_path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    project = raw.get("project")
    if isinstance(project, dict):
        project_id = project.get("project_id")
        if isinstance(project_id, str) and project_id:
            return project_id
        slug = project.get("slug")
        if isinstance(slug, str) and slug:
            return slug
    legacy_project_id = raw.get("project_id")
    if isinstance(legacy_project_id, str) and legacy_project_id:
        return legacy_project_id
    legacy_slug = raw.get("slug")
    if isinstance(legacy_slug, str) and legacy_slug:
        return legacy_slug
    return None


def own_project_identity(cwd: str | None, pinned_project_id: str | None) -> str | None:
    """This session's own project identity: the ``GRAMATR_PROJECT_ID`` pin
    when set (an explicit operator assertion outranks a filesystem walk —
    the same precedence ``/session/start``'s body already gives it, Unit 2's
    fast-follow); otherwise the ``cwd`` captured at session start, walked up
    to the nearest ``.gramatr/project.json``. ``None`` when neither source
    resolves — e.g. a gateway session (no cwd, Unit 2's allow-list) with no
    pin either.
    """
    if pinned_project_id:
        return pinned_project_id
    if cwd:
        return resolve_local_project_identity(cwd)
    return None


def _resolve_target_path(path: str, cwd: str | None) -> str | None:
    """Resolve ``path`` (as the model passed it — absolute, relative, or
    ``~/...`` per ``WRITE_FILE_SCHEMA``/``PATCH_SCHEMA``) to an absolute
    path. A relative path with no session ``cwd`` to resolve it against
    (e.g. a headless/pinned-project session with no real cwd) cannot be
    safely resolved — returns ``None`` rather than guessing against this
    PROCESS's own cwd, which may not be the session's.
    """
    expanded = os.path.expanduser(path)
    if os.path.isabs(expanded):
        return os.path.normpath(expanded)
    if not cwd:
        return None
    return os.path.normpath(os.path.join(cwd, expanded))


def pre_tool_call_decision(
    tool_name: object,
    args: object,
    *,
    cwd: str | None,
    pinned_project_id: str | None,
) -> dict[str, str] | None:
    """Hermes ``pre_tool_call`` result: an ``approve`` directive for a
    cross-project write, or ``None`` (allow — every other tool, every
    same-project write, and every unresolvable case).
    """
    if tool_name not in _GUARDED_TOOLS or not isinstance(args, dict):
        return None
    path = args.get(_PATH_ARG_KEY)
    if not isinstance(path, str) or not path:
        return None

    own_identity = own_project_identity(cwd, pinned_project_id)
    if not own_identity:
        return None

    absolute_target = _resolve_target_path(path, cwd)
    if absolute_target is None:
        return None

    target_identity = resolve_local_project_identity(os.path.dirname(absolute_target))
    if not target_identity or target_identity == own_identity:
        return None

    return {
        "action": "approve",
        "message": (
            f"This session is rooted in project \"{own_identity}\", but {absolute_target} belongs "
            f"to a different project (\"{target_identity}\"). Approve only if this cross-project "
            "write is intentional."
        ),
        "rule_key": RULE_KEY,
    }
