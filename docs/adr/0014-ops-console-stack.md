# ADR 0014: Ops console: FastAPI plus a static page

- **Status:** Accepted, 2026-12-08
- **Decision ID:** D15

## Context

Reviewers need the call plan, records, an escalations queue and KPIs; evaluators must open it without tooling.

## Decision

One FastAPI app serving the mock OMS, a JSON API and a single static HTML/JS page (`src/telecaller/ui/index.html`).

## Why

- One process, no build step; endpoints are tested (`tests/unit/test_api.py`).

## Alternatives considered

| Option | Why not chosen |
|---|---|
| React or Next.js | build tooling and time; UI polish ranks below a working agent |

## Consequences

Plain UI.

## Revisit if

-

## Related

D17
