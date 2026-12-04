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
| `pre_auxiliary_call` | No call. On `aux_task == "compression"` it records the session and Hermes turn the compression runs in. Hermes compression gives the session a new id, possibly mid-turn; a hook that then arrives for the new id in that same turn takes over the old id's grāmatr session (same `gramatr_session_id`, no second `session/start`, no repeated Tier 1), so the turn's closeout and the conversation's later turns stay in one grāmatr session. Manual `/compress` runs outside a turn (no session id in the payload) and is not covered. |
| `on_session_delete` | The same session end, off the hook thread, when Hermes removes a session for good: `reason` `delete` or `archive` ends every id named (including sessions this process never saw, e.g. after a restart); `prune` and `empty_sweep` end only sessions this process is tracking. `profile_repair` (the session moved to another profile and lives on) and unknown reasons end nothing. This is the only end signal the API server gives: `DELETE /api/sessions/{id}` never fires `on_session_finalize` (#7697). Hermes added this hook after `8f81791`; an older Hermes only logs a warning that it is unknown. |
| `pre_tool_call` | Six local-only checks, each fault-isolated: the grāmatr git gate on the `terminal` tool (`git_gate.py`, a port of the Claude Code `PreToolUse` git-gate — blocks `git reset --hard`, pushes that update `main`/`master`, and `git tag` in a Node project without a fresh build); the Quality Gate on `kanban_create` (`kanban_quality_gate.py`, a port of `task-quality-gate`, never `todo_list`); a required-field presence check on grāmatr's own `mcp__gramatr__*` tools (`mcp_input_validator.py`, Step 1 of the Claude Code `input-validator` hook); on `delegate_task`, a `modify` forwarding the calling turn's cached routed context (Quality Gate criteria included) to the delegated child; on `mcp__gramatr__save` (#7733), a `modify` injecting this session's own `client_session_id`/`session_id` when the model omitted them — never `restore`, matching the Claude Code plugin's own fix (#7737); and the cross-project write guard on `write_file`/`patch` (`project_write_guard.py`, a port of `project-write-guard` — escalates a target outside the session's own project to Hermes's human-approval gate). No network call from any of the six. |
| `post_tool_call` | After a successful `git commit` on the `terminal` tool, a mid-turn `auto-save-handoff` with `reason: git-commit` (`git_commit_checkpoint.py`, a port of the Claude Code `PostToolUse` `git-commit-handoff` hook), off the hook thread. Every other tool call is ignored. |

Only the hooks in this table are registered; a hook with no grāmatr job is not
registered at all. `on_session_end` fires every turn, so it is not the session
boundary. `on_session_reset` needs no call: Hermes fires `on_session_finalize`
for the old session before it, and `on_session_start` on the new session's
first turn. `pre_verify` and `pre_gateway_dispatch` have no grāmatr job, and
`pre_gateway_dispatch` gets the live gateway objects with no timeout bound.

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
