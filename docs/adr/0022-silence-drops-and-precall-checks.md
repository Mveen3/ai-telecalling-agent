# ADR 0022: Silence, dropped calls and pre-call checks

- **Status:** Accepted, 2026-12-09. Extends ADR 0008 (phase state machine) and ADR 0020 (hosted demo).
- **Decision ID:** D28

## Context

Three gaps remained in how a call starts and ends:
- **Silence (E31).** In voice, nothing happened when the retailer stopped answering until Pipecat's idle timeout ended the call as `DROPPED`.
- **Drops (E44).** A dropped call kept its draft order, but nobody called back, and the next call started from zero.
- **Calls started by hand (E03, C-2).** The console and the text simulator could call a retailer outside its preferred window, or twice in a day, with no warning and no record.

## Decision

- **Silence ladder** (`DialogueEngine.handle_silence`; voice timer in `DialogueProcessor`):
  - After `endpointing.no_response_s` (7 s) of silence following the agent's line, the agent asks "Hello? Can you hear me?" (in the call language) and repeats the pending question. The timer does not run while either side speaks or a turn is being processed.
  - After `understanding.max_silence_reprompts` (2) re-prompts, it books an automatic retry (`CallbackTask`, reason `no_response`) and closes politely with the outcome `NO_RESPONSE`.
  - At the read-back, a re-prompt repeats the total with the same read-back version, so a later "haan" still confirms the right order.
- **Dropped calls** (`DialogueEngine.close_dropped`):
  - The open cart is stored as a `NOT_PLACED` draft and never confirmed, and stock holds are released (unchanged).
  - If the retailer had been reached (past the opening), an automatic retry is booked `business.retry_gap_min` (30 min) later, inside the retailer's window and calling hours; it points at the dropped call (`resume_call_id`).
  - The next call offers the draft back, right after identity ("Our last call got cut off. The order then had: ... Shall we continue with it?"). A yes restores the lines with stock checked again; the order still needs a read-back and confirmation. A no starts afresh.
  - After `business.max_auto_retries` (2) automatic retries in a day, the task goes to a person (`owner="human"`).
  - A console hang-up is not a drop: no retry is booked.
- **Pre-call check** (`domain/planner.precall_check`) for every call started by hand (console ring, console text call, text simulator):
  - Blocking: the retailer is on the do-not-call list, or the demo clock is outside 09:00-21:00.
  - Warnings: outside the retailer's preferred window (`outside_window`), or a completed call within `business.min_days_between_calls` days (`recent_call`). A dropped or unanswered call does not count, and a due callback waives both.
  - The console shows the warnings with a "Call anyway" button (the text simulator takes `--override`). Each override is stored on the call log as `precall_override:<code>`.

## Why

- **Silence is usually a line problem, not a comprehension problem.** Counting silence as an unclear turn (E53) would hand the call to a person for "low understanding"; a retry is the right outcome for a busy shop or a weak signal.
- **A dropped order is revenue.** The retry with resume recovers it without risking a wrong order: nothing is confirmed without a fresh read-back.
- **Demos need to call any retailer, production must not.** A warning with an audited override lets the panel call R064 (the brief's dialogue) at 17:30, while the record shows the window rule was bypassed on purpose. The planner keeps the same rules as hard filters.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Keep Pipecat's idle timeout only | The retailer hears nothing; no retry; the call looks like a technical failure |
| Treat silence as an unclear turn | Wrongly escalates to a person after 3 silences |
| Auto-confirm the draft on the retry call | Violates explicit confirmation (FR-10, I6) |
| Refuse calls outside the window | The demo could not replay the brief's dialogue at the scheduled time |

## Consequences

- Silence detection depends on the voice timer and VAD; a noisy line that keeps the VAD active delays the re-prompt.
- Retries are booked in SQLite; the planner shows them, but nothing dials them automatically in the prototype.

## Revisit if

- Audio replay shows re-prompts firing while the retailer is still thinking (raise `no_response_s`).
- Production telephony adds network-side drop reasons (busy, unreachable) that need their own retry rules.
