# AUTO-GENERATED — do not edit manually.
# Source: contracts/config/*.yaml
# Generator: contracts/generator/generate.ts
# Run:    pnpm generate:contracts

from typing import Final

# Minimum words per Quality Gate criterion statement -- enforced by task-quality-gate.ts's TaskCreate hook, documented in the QG-scaffold prompt prose
MIN_CRITERION_WORDS: Final[int] = 8
# Maximum words per Quality Gate criterion statement -- same enforcement/documentation split as MIN_CRITERION_WORDS
MAX_CRITERION_WORDS: Final[int] = 12
