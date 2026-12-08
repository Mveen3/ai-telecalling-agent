# ADR 0016: Versioned read-back and an idempotent OMS contract

- **Status:** Accepted, 2026-12-08
- **Decision ID:** D17

## Context

No unconfirmed, outdated or duplicate order may reach the order-management system (CS04, CS17, E26).

## Decision

Every cart change increments a version and invalidates the read-back; `confirm` accepts only the version just read back, with no pending line; the idempotency key is call ID + version; `POST /oms/v1/orders` honours the `Idempotency-Key` header.

## Why

- `test_I6_*`, `test_CS17_*` and `test_FR11_oms_accepts_confirmed_order_once` prove each rule.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Confirm on any "yes" | a yes during or before the read-back would create the wrong order |

## Consequences

A change at the read-back means one more read-back turn.

## Revisit if

-

## Related

D10, D11
