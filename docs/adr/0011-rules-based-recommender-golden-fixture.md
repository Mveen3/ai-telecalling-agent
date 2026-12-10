# ADR 0011: Explainable rules for the planner and recommender, frozen as a golden fixture

- **Status:** Accepted, 2026-12-08
- **Decision ID:** D12, D19, D20

## Context

Recommendations must be explainable to a retailer in one sentence and reproducible; the synthetic data has 100 retailers and no co-purchase signal (SKU-pair lift 0.60-1.29).

## Decision

Rules with reason codes (`docs/design/BUSINESS_LOGIC.md`), with refinements found by an independent data check: value-based opportunity, trade-ups only when the smaller pack is due, tier-first cross-sell, volume-sized trade-ups, substitute groups, sanity limits calibrated to per-SKU history, exact arithmetic. A reference script writes a golden fixture that the domain engine must reproduce.

## Why

- The engine reproduces the fixture exactly (`tests/unit/test_business_logic_golden.py`); a second, independent script found no mismatches.
- Floats misround 5 suggestions and 1 due flag; tier-first ranking makes R064's cross-sell its own due Saffola Gold 1 L (CS14).

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Collaborative filtering or association rules | no signal in this data; not explainable |
| Let the LLM choose products | popularity bias; ungrounded |

## Consequences

Weights and thresholds are assumptions to tune in a pilot (`docs/business/ASSUMPTIONS.md`).

## Revisit if

Real data shows co-purchase structure or the pilot favours different weights.

## Related

D23
