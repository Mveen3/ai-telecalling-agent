# ADR 0010: SQLite (WAL) behind a repository interface

- **Status:** Accepted, 2026-12-08; amended 2026-12-09 (stock is checked and written in one transaction)
- **Decision ID:** D11

## Context

The prototype needs durable records, transactional orders with stock effects, and a path to a production database or a distributor API. Several calls can sell from the same distributor's stock at the same time, so a stock check and the write that depends on it must not be separated.

## Decision

`SQLiteRepository` (WAL mode) behind a `Repository` interface: master data seeded from the workbook, runtime records as validated JSON, confirmed orders with a UNIQUE idempotency key, and in-cart stock holds with an expiry.

Stock rule (invariants I2 and I2b): `available_now` is the distributor's stock minus confirmed orders and other calls' active holds, and it is enforced twice, each time as one check-and-write in a single `BEGIN IMMEDIATE` transaction:
- **When a cart line is added or changed:** `try_hold` measures `available_now` and writes the call's hold in the same transaction, so two calls cannot both pass the check before either holds the units.
- **At confirmation:** `place_order` re-checks every line against `available_now` and stores the order and releases the call's holds in the same transaction. If a line is now short (for example, the call's hold expired during a long call and another call took the units), nothing is stored, the cart returns `STOCK_CHANGED` with the short lines, and the agent reads the changed lines back to the retailer for a fresh confirmation.

## Why

- Zero operations on a laptop; a confirmed order and its stock effect commit together.
- Two calls cannot sell the same unit: the check and the write share one transaction both when holding and when confirming. Tests: `test_I2_ten_concurrent_carts_never_confirm_more_than_the_snapshot` (10 threads racing for 8 units), `test_I2b_try_hold_checks_and_holds_in_one_step`, `test_I2_confirm_rechecks_stock_after_a_hold_expired` and the sequential `test_I2b_*` cases.
- A separate check followed by a separate write was measured to oversell under concurrency (80 units confirmed against 8 in stock with 10 concurrent carts), and confirming without a re-check sold units whose hold had expired. Both paths are now closed.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Postgres now | operations overhead for a single-node demo |
| In-memory only | no durable records for the console or evaluation |
| Check in Python, then write (two steps under the repository lock) | measured oversell: another call can write between the check and the hold |
| Trust in-cart holds at confirmation (no re-check) | a hold can expire during a long call (900 s lifetime), and its units may already be sold |

## Consequences

One writer process: `BEGIN IMMEDIATE` serialises stock writes, which is fine at demo volume (at most 3 concurrent calls). Each instance has its own SQLite file, so the deployment runs a single instance. Production moves records to Postgres with the same check-and-write rule as row-level stock reservations, plus shared state in Redis and an OMS outbox (`docs/business/ROADMAP.md` section 2).

## Revisit if

Multi-instance deployment, or write contention on stock rows becomes measurable.

## Related

D17 (ADR 0016: versioned confirmation and idempotent OMS)
