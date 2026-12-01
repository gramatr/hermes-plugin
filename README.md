# grāmatr Hermes Agent plugin

A [Hermes Agent](https://hermes-agent.nousresearch.com/docs/user-guide/features/plugins)
(Nous Research) plugin that gives a Hermes agent the same grāmatr session and
turn lifecycle a human user's Claude Code session gets. Hermes plugins are
Python (every other grāmatr client integration is Node/TypeScript), so this
package lives under `packages/` by directory convention only — it is **not** a
pnpm workspace member and carries no `package.json`.

Tracked in [gramatr/gramatr#6850](https://github.com/gramatr/gramatr/issues/6850).
This plugin is reference implementation #1 of the runtime-agnostic agent turn
contract: `docs/scope/agent-runtime-turn-contract-2026-11-30.md`.

## Install

The plugin is published on every grāmatr release to
[github.com/gramatr/hermes-plugin](https://github.com/gramatr/hermes-plugin),
whose root is this plugin directory (`plugin.yaml` + the Python package), the
layout Hermes's git installer expects:

```bash
hermes plugins install gramatr/hermes-plugin   # clones into $HERMES_HOME/plugins/gramatr/
hermes plugins enable gramatr                  # if the installer left it disabled
hermes gramatr connect-mcp                     # adds grāmatr's MCP server to config.yaml
```

Then put the credential in the profile's environment (`GRAMATR_TOKEN`, see
Configuration). `hermes plugins check` compares the installed commit with the
mirror's `main` branch.

`gramatr setup hermes` (from the grāmatr npm client) does the same from a
grāmatr install: it copies this directory into `$HERMES_HOME/plugins/gramatr/`,
then runs `hermes plugins enable gramatr` and `hermes gramatr connect-mcp`. If
the `hermes` CLI is not on PATH it says so and prints the config.yaml settings.

## What it does

Every grāmatr call is a direct, host-side REST call — none is made by the model
(the #7611 pattern; `gramatr_plugin/lifecycle.py` is the Python counterpart of
`packages/opencode-plugin/src/index.ts`).

| Hermes hook | grāmatr call |
|---|---|
| `on_session_start` | `POST /api/v1/session/start` — starts the grāmatr session and loads the previous handoff. |
| `pre_llm_call` | `POST /api/v1/route` with the grāmatr session; the rendered `gmtr.intelligence.contract.v2` packet is returned as `{"context": ...}`. A session's first turn also carries the Tier 1 contract and the previous handoff. |
| `post_llm_call` | Turn closeout, off the hook thread: `turns/{turn_id}/response`, `turn-feedback`, `classification/feedback/auto`, `reflection/auto`, `auto-save-handoff`. |
| `on_session_finalize` | Final `auto-save-handoff`, then `POST /api/v1/session/end`. |
| `pre_tool_call` | The grāmatr git gate on the `terminal` tool (`git_gate.py`, a port of the Claude Code `PreToolUse` git-gate): blocks `git reset --hard`, pushes that update `main`/`master`, and `git tag` in a Node project without a fresh build. No network call. |

`on_session_end`, `on_session_reset`, `pre_verify` and `pre_gateway_dispatch`
are registered log-only. Hermes fires `on_session_finalize` for the old session
before `on_session_reset`, and `on_session_start` on the new session's first
turn, so a `/new` needs no extra grāmatr call.

Hook names and kwargs are the ones Hermes passes at the commit Raven pins
(NousResearch/hermes-agent `8f81791`). Hermes fires `on_session_end` at the end
of every turn, so it is not used as the session boundary.

Context is delivered only by returning it from `pre_llm_call`. No config key
gates that. `ctx.inject_message()` is not used: in Hermes it queues a new user
turn, and outside the CLI it needs `allow_gateway_injection` plus a session key.

Everything fails open. With no credential, or with grāmatr unreachable, a Hermes
turn proceeds normally; a route failure is logged once (WARNING), then at DEBUG.

## Configuration

- **Credential** — `GRAMATR_TOKEN` (or `GRAMATR_API_KEY`) in the Hermes profile's
  environment: a bearer token the grāmatr gateway accepts for the agent's own
  principal. Read fresh on every call, so rotation needs no restart. Personal
  `gramatr_sk_` keys are disabled by default on the gateway (#4881).
- **Endpoint** — `GRAMATR_URL` (default `https://api.gramatr.com/mcp`; the `/mcp`
  suffix is stripped for REST).
- **MCP** — `hermes gramatr connect-mcp` adds grāmatr's MCP server (search,
  memory, entities) to the active profile's `$HERMES_HOME/config.yaml` through
  Hermes's own config API, so `${VAR}` references are never expanded into the
  file. The entry sends `x-mcp-client: hermes` on every request
  (`MCP_CLIENT_HEADER`), so the server withholds `route_request` and
  `classification_feedback`, which this plugin already calls. The header
  references `GRAMATR_API_KEY` when that is set, otherwise `GRAMATR_TOKEN`:

  ```yaml
  mcp_servers:
    gramatr:
      url: https://api.gramatr.com/mcp
      headers:
        Authorization: "Bearer ${GRAMATR_TOKEN}"
        x-mcp-client: hermes
  ```

A Python (`plugin.yaml`) plugin cannot declare MCP servers in Hermes (only a
portable `plugin.json` Agent Plugin can, and those run no Python), which is why
this is a CLI command and not part of loading the plugin.

## Regenerating the contract

```bash
# from the repo root
pnpm generate:contracts   # rewrites gramatr_plugin/generated/instruction_blocks.py
```

Never hand-edit files under `gramatr_plugin/generated/`.

## Development

```bash
cd packages/hermes-plugin
python3 -m pytest tests/
ruff check gramatr_plugin tests
pyright gramatr_plugin
```
