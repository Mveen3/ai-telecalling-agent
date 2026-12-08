# ADR 0015: A project virtual environment

- **Status:** Accepted, 2026-12-08 (decided by the project owner)
- **Decision ID:** D16

## Context

Evaluators must reproduce the environment with standard tools.

## Decision

`python3 -m venv .venv`, pinned `requirements*.txt`, `pip install -e .`.

## Why

- Standard, reproducible, no extra installers.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| A conda environment | less common for evaluators; not needed (no GPU dependency in the core) |

## Consequences

-

## Revisit if

-

## Related

-
