"""Git behavioral gate for Hermes's ``pre_tool_call`` hook.

Python port of ``packages/mcp/src/hooks/git-gate.ts`` (the Claude Code / Codex
``PreToolUse`` Bash hook), applied to Hermes's ``terminal`` tool:

1. ``git reset --hard`` — blocked (needs the user's explicit confirmation).
2. ``git push`` that updates ``main``/``master`` — blocked (use a PR).
3. ``git tag`` (creation) in a Node/pnpm project — blocked unless every package
   that declares a ``dist/`` entry has a fresh build.

Every other command is allowed. Keep the decision logic in step with the TS
source; ``tests/test_git_gate.py`` mirrors its unit tests.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger("gramatr.hermes")

TERMINAL_TOOL_NAMES: frozenset[str] = frozenset({"terminal"})


@dataclass(frozen=True)
class GateDecision:
    allow: bool
    reason: str = ""


_ALLOW = GateDecision(allow=True)


def _read_package_json(directory: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((directory / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _workspaces_patterns(pkg: dict[str, Any] | None) -> list[str] | None:
    if pkg is None:
        return None
    workspaces = pkg.get("workspaces")
    if isinstance(workspaces, dict):
        workspaces = workspaces.get("packages")
    if isinstance(workspaces, list):
        return [p for p in workspaces if isinstance(p, str)]
    return None


def is_monorepo(work_dir: Path) -> bool:
    if (work_dir / "pnpm-workspace.yaml").exists():
        return True
    return bool(_workspaces_patterns(_read_package_json(work_dir)))


_TOP_LEVEL_KEY = re.compile(r"^[A-Za-z0-9_-]+\s*:")
_LIST_ITEM = re.compile(r"""^\s*-\s*(?:"([^"]+)"|'([^']+)'|(\S+))\s*$""")


def _read_pnpm_workspace_patterns(work_dir: Path) -> list[str] | None:
    try:
        body = (work_dir / "pnpm-workspace.yaml").read_text(encoding="utf-8")
    except OSError:
        return None
    patterns: list[str] = []
    in_packages = False
    for raw in body.splitlines():
        line = re.sub(r"#.*$", "", raw).rstrip()
        if not line.strip():
            continue
        if re.match(r"^packages\s*:", line):
            in_packages = True
            continue
        if in_packages:
            if _TOP_LEVEL_KEY.match(line):
                in_packages = False
                continue
            match = _LIST_ITEM.match(line)
            if not match:
                return None
            patterns.append(match.group(1) or match.group(2) or match.group(3) or "")
    return patterns


def _expand_simple_glob(work_dir: Path, pattern: str) -> list[Path] | None:
    if "**" in pattern or re.search(r"[\[\]{}]", pattern):
        return None
    current = [work_dir]
    for segment in (s for s in pattern.split("/") if s):
        nxt: list[Path] = []
        if segment == "*":
            for directory in current:
                try:
                    nxt.extend(child for child in directory.iterdir() if child.is_dir())
                except OSError:
                    continue
        elif "*" in segment:
            return None
        else:
            nxt.extend(d / segment for d in current if (d / segment).is_dir())
        current = nxt
    return current


def list_workspace_packages(work_dir: Path) -> list[Path]:
    patterns = _read_pnpm_workspace_patterns(work_dir)
    if not patterns:
        patterns = _workspaces_patterns(_read_package_json(work_dir))
    if not patterns:
        return []
    found: dict[str, Path] = {}
    for pattern in patterns:
        expanded = _expand_simple_glob(work_dir, pattern)
        if expanded is None:
            logger.debug("git gate: complex workspace glob, single-package check", extra={"glob": pattern})
            return []
        for directory in expanded:
            if (directory / "package.json").exists():
                found[str(directory)] = directory
    return list(found.values())


_DIST_REF = re.compile(r"(^|/)dist/")


def _references_dist(value: object) -> bool:
    if isinstance(value, str):
        return bool(_DIST_REF.search(value))
    if isinstance(value, list):
        return any(_references_dist(v) for v in value)
    if isinstance(value, dict):
        return any(_references_dist(v) for v in value.values())
    return False


def package_declares_dist_entry(pkg: dict[str, Any]) -> bool:
    for field in ("main", "module", "types", "typings"):
        value = pkg.get(field)
        if isinstance(value, str) and _DIST_REF.search(value):
            return True
    return _references_dist(pkg.get("exports")) or _references_dist(pkg.get("bin"))


def _newest_mtime(directory: Path, predicate: Callable[[str], bool]) -> tuple[float, str]:
    newest: tuple[float, str] = (0.0, "")
    for root, dirs, files in os.walk(directory):
        dirs[:] = [d for d in dirs if d != "node_modules"]
        for name in files:
            full = os.path.join(root, name)
            if not predicate(full):
                continue
            try:
                mtime = os.stat(full).st_mtime
            except OSError:
                continue
            if mtime > newest[0]:
                newest = (mtime, full)
    return newest


def _is_buildable_source(path: str) -> bool:
    if not path.endswith((".ts", ".tsx")) or path.endswith(".d.ts"):
        return False
    if path.endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx")):
        return False
    normalized = path.replace(os.sep, "/")
    return "/__tests__/" not in normalized and "/test/" not in normalized


def verify_package_built(pkg_path: Path) -> GateDecision:
    pkg = _read_package_json(pkg_path)
    if pkg is None or not package_declares_dist_entry(pkg):
        return _ALLOW
    name = pkg.get("name")
    pkg_name = name if isinstance(name, str) and name else str(pkg_path)

    dist_dir = pkg_path / "dist"
    if not dist_dir.exists():
        return GateDecision(False, f"Run pnpm build before tagging. No dist/ directory in {pkg_name}.")
    newest_dist, _ = _newest_mtime(dist_dir, lambda p: p.endswith(".js"))
    if newest_dist == 0:
        return GateDecision(False, f"Run pnpm build before tagging. No .js files in dist/ for {pkg_name}.")

    src_dir = pkg_path / "src"
    if src_dir.exists():
        newest_src, src_path = _newest_mtime(src_dir, _is_buildable_source)
        if newest_src > newest_dist:
            return GateDecision(
                False, f"Stale build for {pkg_name}: {src_path} newer than dist/. Re-run pnpm build."
            )
    return _ALLOW


def verify_build_before_tag(work_dir: Path) -> GateDecision:
    if is_monorepo(work_dir):
        packages = list_workspace_packages(work_dir)
        if not packages:
            return verify_package_built(work_dir)
        for pkg_path in packages:
            decision = verify_package_built(pkg_path)
            if not decision.allow:
                return decision
        return _ALLOW
    return verify_package_built(work_dir)


def _is_protected_branch_ref(ref: str) -> bool:
    return ref in {"main", "master", "refs/heads/main", "refs/heads/master"} or ref.endswith(
        ("/main", "/master")
    )


def _pushes_to_protected(command: str) -> bool:
    for token in command.split():
        if token.startswith("-"):
            continue
        _, colon, remote = token.partition(":")
        if _is_protected_branch_ref(remote if colon else token):
            return True
    return False


_TAG_READ_ONLY_FLAG = re.compile(r"^(-l|--list|-v|--verify|-n|--contains|--points-at)$")


def _is_read_only_tag(command: str) -> bool:
    args = re.sub(r"^git\s+tag\b", "", command).split()
    only_read_only = all(_TAG_READ_ONLY_FLAG.match(a) or not a.startswith("-") for a in args)
    return only_read_only and any(_TAG_READ_ONLY_FLAG.match(a) for a in args)


# #7692 — the entry check used to be `trimmed.startswith("git ")` against the
# WHOLE command string, and each gate's regex assumed the subcommand
# immediately follows `git`. Two live bypasses found during this plugin's own
# install test against a real Hermes (gramatr/gramatr#7677 Unit 0,
# 2026-12-02): a command chain (`cd dir && git reset --hard`) never even
# starts with `git`, and a git global option before the subcommand
# (`git -C dir reset --hard`) breaks the `^git\s+reset\s+--hard` prefix
# match. Fixed by scanning every command-separated segment for a git
# invocation and normalizing past any leading global options before the
# three gates run — mirrors the fix in the TS source this file is a port of.

_COMMAND_SEPARATOR_RE = re.compile(r"&&|\|\||;|\||\$\(|`|\n")

# Git global options that take their value as a SEPARATE token (`-C <dir>`, not `-C<dir>`).
_GIT_GLOBAL_FLAGS_WITH_SEPARATE_ARG = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--exec-path"}
)


def _split_into_command_segments(command: str) -> list[str]:
    """Split a shell command into candidate segments, any of which may itself be a git invocation."""
    return [s.strip() for s in _COMMAND_SEPARATOR_RE.split(command) if s.strip()]


def _normalize_git_invocation(segment_raw: str) -> str | None:
    """If `segment_raw` is a git invocation, re-point it past any leading global
    options so the existing subcommand regexes (which assume the subcommand
    immediately follows `git`) still match. None for a non-git segment or a
    bare `git` with no subcommand."""
    segment = segment_raw
    while segment and segment[0] in " \t({":
        segment = segment[1:]
    segment = segment.strip()
    if not re.match(r"^git(\s|$)", segment):
        return None

    tokens = segment.split()
    i = 1  # skip "git" itself
    while i < len(tokens) and tokens[i].startswith("-") and tokens[i] != "-":
        i += 2 if tokens[i] in _GIT_GLOBAL_FLAGS_WITH_SEPARATE_ARG else 1
    remaining_args = tokens[i:]
    if not remaining_args:
        return None
    return "git " + " ".join(remaining_args)


def _run_git_gates_on_invocation(normalized: str, full_command_for_message: str, cwd: str | None) -> GateDecision:
    """The three gates, run against one already-normalized git invocation."""
    if re.match(r"^git\s+reset\s+--hard", normalized):
        return GateDecision(
            False,
            "Destructive git command blocked by the grāmatr git gate. Ask the user to confirm "
            f"they want this operation; if they do, they can run it themselves: {full_command_for_message}",
        )

    if re.match(r"^git\s+push\b", normalized) and _pushes_to_protected(normalized):
        return GateDecision(
            False,
            "Use a PR to push to main. Direct pushes to main/master are not allowed. If this is "
            f"confirmed deliberate, the user can run it themselves: {full_command_for_message}",
        )

    if re.match(r"^git\s+tag\b", normalized) and not _is_read_only_tag(normalized):
        work_dir = Path(cwd or os.getcwd())
        if (work_dir / "Cargo.toml").exists() or not (work_dir / "package.json").exists():
            return _ALLOW
        pkg = _read_package_json(work_dir)
        if pkg is None:
            return GateDecision(
                False, "Run pnpm build and build-all-targets before tagging. Could not verify build artifacts."
            )
        if not pkg.get("version"):
            return GateDecision(False, "Cannot read version from package.json. Run pnpm build before tagging.")
        return verify_build_before_tag(work_dir)

    return _ALLOW


def check_git_command(command: str, cwd: str | None = None) -> GateDecision:
    trimmed = command.strip()

    for segment in _split_into_command_segments(trimmed):
        normalized = _normalize_git_invocation(segment)
        if normalized is None:
            continue
        decision = _run_git_gates_on_invocation(normalized, trimmed, cwd)
        if not decision.allow:
            return decision

    return _ALLOW


def pre_tool_call_decision(tool_name: object, args: object) -> dict[str, str] | None:
    """Hermes ``pre_tool_call`` result: ``{"action": "block", "message"}`` or ``None``."""
    if tool_name not in TERMINAL_TOOL_NAMES or not isinstance(args, dict):
        return None
    command = args.get("command")
    if not isinstance(command, str) or not command:
        return None
    workdir = args.get("workdir") or args.get("cwd")
    decision = check_git_command(command, workdir if isinstance(workdir, str) and workdir else None)
    if decision.allow:
        return None
    return {"action": "block", "message": decision.reason}


_GIT_COMMIT = re.compile(r"^git\s+commit(?:\s|$)")


def is_git_commit_command(command: str) -> bool:
    """Whether ``command`` is a ``git commit`` invocation (Unit 4, #7677).

    Shares ``check_git_command``'s own ``git ``/``git\\t`` prefix check rather
    than a separate parser, so a non-git command is rejected the same way in
    both places.
    """
    trimmed = command.strip()
    if not (trimmed.startswith("git ") or trimmed.startswith("git\t")):
        return False
    return bool(_GIT_COMMIT.match(trimmed))
