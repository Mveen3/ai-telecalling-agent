# ADR 0010: SQLite (WAL) behind a repository interface

- **Status:** Accepted, 2026-12-08
- **Decision ID:** D11

## Context

The prototype needs durable records, transactional orders with stock effects, and a path to a production database or a distributor API.

## Decision

`SQLiteRepository` (WAL mode) behind a `Repository` interface: master data seeded from the workbook, runtime records as validated JSON, confirmed orders with a UNIQUE idempotency key, and in-cart stock holds.

## Why

- Zero operations on a laptop; a confirmed order and its stock effect commit together.
- `available_now` subtracts confirmed orders and other calls' holds, so two calls cannot sell the same unit (`test_I2b_*`).

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Postgres now | operations overhead for a single-node demo |
| In-memory only | no durable records for the console or evaluation |

## Consequences

One writer process; production moves to Postgres plus a session store (`docs/ROADMAP.md`).

## Revisit if

Multi-instance deployment.

## Related

D17
