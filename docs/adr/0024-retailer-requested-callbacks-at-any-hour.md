# ADR 0024: Callbacks at the hour the retailer asks for

- **Status:** Accepted, 2026-12-10. Amends ADR 0022 (pre-call checks).
- **Decision ID:** D30

## Context

In the live test the retailer said "5:00 बजे सुबह में call करना". The resolver moved every requested time into 09:00-21:00 and proposed the adjusted time, so the agent argued with the retailer about the hour. TRAI's calling-hours rule targets unsolicited promotional calls. A call back at a time the retailer chose is a call the retailer asked for.

## Decision

- `resolve_callback_time(..., keep_requested_hour=True)` (used for every callback from the engine) keeps the hour the retailer named. It also reads "din mein 2 baje" as 14:00 and "raat 11 baje" as 23:00, and treats a past time as tomorrow. A time outside the calling hours sets `outside_hours=True`.
- The booked `CallbackTask` then carries the audit flag `requested_outside_calling_hours`.
- `planner.precall_check` lets a due callback the retailer asked for (owner `agent`, reason not `call_dropped`/`no_response`, due within `business.requested_callback_grace_min` = 60 min) go ahead outside the calling hours, and returns the audit flag `requested_callback_outside_hours`; `override_flags` stores it on the call log.
- Calls the planner starts on its own, and automatic retries, keep the 09:00-21:00 hours.
- The agent never books a callback the retailer did not accept: an unanswered callback offer closes the call without a task.

## Why

- Respecting the retailer's own time is the polite and compliant choice, and the audit flag keeps every exception visible.
- Automatic retries were not asked for, so they stay inside the hours.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Always adjust into 09:00-21:00 | Argues with the retailer; the live call found it awkward |
| Allow any hour for every call | Breaks the calling-hours rule for unsolicited calls |
| Ask a person to approve each early or late callback | Slow; the audit flag gives the same oversight after the fact |

## Revisit if

- Legal review reads the TRAI rules as covering requested callbacks too. In that case, set `requested_callback_grace_min` to 0 and restore the adjustment.
