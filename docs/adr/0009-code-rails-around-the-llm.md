# ADR 0009: Code rails around the LLM; SKU and quantity rules

- **Status:** Accepted, 2026-12-08
- **Decision ID:** D10, D21, D22

## Context

In our spikes LLMs claimed to have noted things without calling a tool, expanded product words, assumed pack sizes, and re-greeted mid-call; STT produced brand near-misses and number homophones.

## Decision

Re-resolve every SKU from the retailer's raw words; reject values the retailer did not say; confirm a new value given without change words; output rails for grounded numbers, surfaced products, false action claims, re-greeting and promises; resolver rules for families, units, "Advansed" and the Saffola Gold pack; history quoted per SKU with its date.

## Why

- Each rail answers a failure seen in our own tests (`docs/design/MODEL_SELECTION.md` 4.1, 4.2).
- Every resolver ambiguity set and 55 quantity expressions are unit-tested.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Trust the LLM's tool arguments | the spike showed wrong products and packs |
| Clarify everything | over-asking hurts naturalness |

## Consequences

Rules need native-speaker extension (word lists) and maintenance from reviewer resolutions.

## Revisit if

Over-asking exceeds one clarification per call in audio replay.

## Related

D04, D23
