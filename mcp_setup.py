"""Wire grāmatr's MCP server into the active Hermes profile's ``config.yaml``.

Hermes only lets a portable (``plugin.json``) Agent Plugin declare MCP servers;
a Python (``plugin.yaml``) plugin like this one cannot. So the plugin registers
a Hermes CLI command, ``hermes gramatr connect-mcp``, that adds the
``mcp_servers.gramatr`` entry through Hermes's own ``load_config`` /
``save_config`` — the same path ``hermes mcp add`` uses — so it lands in the
active profile's config.yaml (``$HERMES_HOME/config.yaml``, default
``~/.hermes/config.yaml``) and ``${VAR}`` references are never expanded into
plaintext on save.

The entry sends ``x-mcp-client: hermes`` on every request so the server
withholds ``route_request`` and ``classification_feedback``, which this plugin
already calls over REST (REST_BYPASS_MCP_CLIENTS).
"""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable, Mapping
from typing import Any

from .client import DEFAULT_MCP_URL

SERVER_NAME = "gramatr"
CLI_COMMAND = "gramatr"

# Live-verified 2026-12-03 against real Hermes v0.23.5 (ansible/bws-ansible,
# #7677 follow-up): Hermes's own hooks.output_spill.max_chars default is
# 10000, and the first turn's Tier 1 contract + v2 packet together run past
# that (~10.3k chars observed), so Hermes silently truncated pre_llm_call's
# returned context to a ~1.4k preview on EVERY new session. Raised well above
# the observed size rather than trimmed to fit it, since the packet grows with
# future instruction_blocks additions.
MIN_HOOK_OUTPUT_SPILL_MAX_CHARS = 60000

ConfigLoader = Callable[[], dict[str, Any]]
ConfigSaver = Callable[[dict[str, Any]], object]


def _token_env_var(env: Mapping[str, str]) -> str:
    """The env var the Authorization header references: the one the plugin's
    REST client would use (``GRAMATR_API_KEY`` wins over ``GRAMATR_TOKEN``)."""
    return "GRAMATR_API_KEY" if (env.get("GRAMATR_API_KEY") or "").strip() else "GRAMATR_TOKEN"


def build_mcp_server_entry(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    source = os.environ if env is None else env
    url = ((source.get("GRAMATR_URL") or "").strip() or DEFAULT_MCP_URL).rstrip("/")
    return {
        "url": url,
        "headers": {
            "Authorization": f"Bearer ${{{_token_env_var(source)}}}",
            "x-mcp-client": "hermes",
        },
        "enabled": True,
    }


def _ensure_output_spill_max_chars(config: dict[str, Any]) -> bool:
    """Raise ``hooks.output_spill.max_chars`` to ``MIN_HOOK_OUTPUT_SPILL_MAX_CHARS``
    when it's below that floor (including Hermes's own un-set 10000 default).
    Never lowers a value already at or above the floor — a user who set it
    even higher keeps their own setting. Returns True when the config changed.
    """
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
        config["hooks"] = hooks
    output_spill = hooks.get("output_spill")
    if not isinstance(output_spill, dict):
        output_spill = {}
        hooks["output_spill"] = output_spill
    current = output_spill.get("max_chars")
    if isinstance(current, (int, float)) and current >= MIN_HOOK_OUTPUT_SPILL_MAX_CHARS:
        return False
    output_spill["max_chars"] = MIN_HOOK_OUTPUT_SPILL_MAX_CHARS
    return True


def connect_mcp(
    load_config: ConfigLoader,
    save_config: ConfigSaver,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Add or update ``mcp_servers.gramatr``, and raise
    ``hooks.output_spill.max_chars`` above the plugin's first-turn payload
    size if it isn't already. Returns True when config changed."""
    entry = build_mcp_server_entry(env)
    config = load_config()
    servers = config.get("mcp_servers")
    if not isinstance(servers, dict):
        servers = {}
        config["mcp_servers"] = servers
    servers_changed = servers.get(SERVER_NAME) != entry
    if servers_changed:
        servers[SERVER_NAME] = entry
    spill_changed = _ensure_output_spill_max_chars(config)
    if not servers_changed and not spill_changed:
        return False
    save_config(config)
    return True


# hermes_cli is importable only inside the Hermes host process.
def _hermes_security_issues(entry: dict[str, Any]) -> list[str]:
    from hermes_cli.mcp_security import validate_mcp_server_entry  # pyright: ignore[reportMissingImports]

    return validate_mcp_server_entry(SERVER_NAME, entry)


def _cmd_connect_mcp(_args: argparse.Namespace) -> int:
    from hermes_cli.config import get_config_path, load_config, save_config  # pyright: ignore[reportMissingImports]

    issues = _hermes_security_issues(build_mcp_server_entry())
    if issues:
        for issue in issues:
            print(f"[gramatr] {issue}")
        print("[gramatr] MCP server entry NOT saved.")
        return 1
    changed = connect_mcp(load_config, save_config)
    verb = "Added" if changed else "Already present:"
    print(f"[gramatr] {verb} mcp_servers.{SERVER_NAME} in {get_config_path()}")
    return 0


def _setup_cli(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="gramatr_command", required=True)
    connect = sub.add_parser(
        "connect-mcp",
        help="Add grāmatr's MCP server (search, memory, entities) to this profile's config.yaml",
    )
    connect.set_defaults(func=_cmd_connect_mcp)


def register_cli(ctx: object) -> None:
    """Register ``hermes gramatr ...`` when the host supports plugin CLI commands."""
    register_cli_command = getattr(ctx, "register_cli_command", None)
    if register_cli_command is None:
        return
    register_cli_command(
        CLI_COMMAND,
        "grāmatr plugin commands",
        _setup_cli,
        description="grāmatr plugin commands (connect-mcp: wire grāmatr's MCP server into config.yaml).",
    )
