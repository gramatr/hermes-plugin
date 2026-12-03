# AUTO-GENERATED — do not edit manually.
# Source: contracts/config/tool-input-rules.yaml
# Generator: contracts/generator/generate.ts
# Run:    pnpm generate:contracts
#
# Required-field-presence subset of TOOL_INPUT_RULES
# (packages/mcp/src/hooks/generated/schema-constants.ts) — see
# contracts/config/tool-input-rules.yaml's header for why this is a
# separate, narrower contract rather than a re-derivation of that one.

from typing import Final

TOOL_INPUT_RULES: Final[dict[str, tuple[str, ...]]] = {
    "create_entity": ("name", "entity_type", "project_id"),
    "update_entity": ("entity_id",),
    "add_observation": ("entity_id", "content"),
    "search_semantic": ("query",),
    "search_entities": (),
    "create_relation": ("source_entity_id", "target_entity_id", "relation_type"),
    "mark_entity_inactive": ("entity_id",),
    "mark_observation_inactive": ("observation_id",),
    "reactivate_entity": ("entity_id",),
    "get_entities": ("entity_ids",),
    "list_entities": (),
}
