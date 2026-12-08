# ADR 0008: A deterministic phase state machine

- **Status:** Accepted, 2026-12-08
- **Decision ID:** D09

## Context

A sales call has a required order: disclose, verify identity, state the purpose, capture, recommend, read back, confirm, close; history must stay hidden before identity is verified.

## Decision

Phases `OPENING → PURPOSE → ORDER_CAPTURE ⇄ CLARIFY → REPLENISH → CROSS_SELL → READ_BACK → CONFIRM → CLOSE` with exits and interrupts, a pending-question model, and per-phase tools, implemented in plain Python (`dialogue/engine.py`).

## Why

- The model cannot skip the disclosure or the read-back; privacy before identity is structural (CS15).
- Every transition is covered by an offline scenario test.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| One free-form agent with all tools | can skip phases or leak history |
| Pipecat Flows | ties the logic to the voice framework |

## Consequences

New conversation paths need code and a test, not just a prompt change.

## Revisit if

-

## Related

D02, D23
