# ADR 0025: Asynchronous text-message channel on the same dialogue engine

- **Status:** Accepted, 2026-12-10. Builds on ADR 0002 (engine outside the framework), ADR 0008 (phase state machine),
  ADR 0009 (code rails) and ADR 0020 (hosted demo).
- **Decision ID:** D31
- **Detail:** [docs/design/MESSAGING.md](../design/MESSAGING.md)

## Context

Many kirana owners answer a text sooner than a call during busy hours, and a reorder nudge does not need a live
conversation. The assistant should:
- message a retailer on its own when a product is due;
- not wait for the answer;
- reply at once whenever the retailer writes back, even hours later, with the conversation so far as context;
- keep every guardrail of the voice call: AI disclosure, opt-out, do-not-call, stock at the mapped distributor,
  read-back confirmation before an order, complaints, callbacks and escalation.

## Decision

- **One engine session per text thread.** `MessagingService` (`src/telecaller/messaging/`) keeps a live
  `DialogueEngine` session per thread (channel `text_msg`) and feeds each retailer message to `ENGINE.handle`.
  Context, phase, cart and rails are the engine's own; the channel adds no business logic.
- **Thread lifecycle.** A thread opens with the assistant's first message (`ENGINE.start(..., opening=True)`) or
  with the retailer's first message (`opening=False`: no opening, the engine answers the message). It closes when
  the engine closes the session, or after 24 h idle (outcome `NO_RESPONSE`, draft kept, no automatic retry).
- **Durable messages, in-memory sessions.** Every message is a `TextMessage` record in the existing SQLite repository.
  After a restart, the next reply opens a fresh session on the same thread, with no opening.
- **Turns serialised per retailer** with a lock, and run in worker threads (`asyncio.to_thread`), so two quick
  messages can never interleave inside one session, and the event loop never blocks on an LLM call.
- **In-process scheduler.** An `OutreachScheduler` task in the FastAPI lifespan runs one outreach round every 30 min.
  A round takes the planner's ranking over all windows, top 3 per round, and skips:
  - do-not-call retailers;
  - retailers with no due SKU in stock;
  - retailers with an active thread or a ring/call;
  - retailers inside the 24 h cooldown.
  Proactive messages obey calling hours; replies do not. `MESSAGING_OUTREACH=off` disables the scheduler.
- **Push over the existing WebSockets.** The phone gets `message` and `typing` frames on `/ws/device`; the console
  gets `message.new` on its event socket. No new socket and no polling.
- **Feature detection.** The service uses `text_msg` only when the engine's `start` accepts `opening` and the order
  schema accepts `text_msg`. Otherwise it falls back to `text_sim` with the call opening, so the channel never breaks
  when one side is older.
- **STOP.** The engine handles opt-out sentences ("don't call me again"). A bare keyword ("STOP", "unsubscribe")
  that the engine's rules did not record as an opt-out is caught by the channel: it writes the `DNCUpdate`, closes
  the thread and sends the acknowledgement. Compliance does not depend on one component noticing a phrase.

## Alternatives considered

| Option | Why not now |
|---|---|
| WhatsApp Business Platform (Cloud API) | The production route. It needs a verified business, a registered number and pre-approved templates for the first proactive message. The service is shaped so that a webhook adapter can call `reply()` and a sender can wrap `send()`. |
| SMS gateway (DLT-registered route) | Needs DLT entity, header and template registration under TRAI rules; one-way templates fit a reorder nudge, not a conversation. Same adapter seam as WhatsApp. |
| Cloud Scheduler + Cloud Tasks instead of the in-process scheduler | More reliable across instances, but the demo runs one Cloud Run instance. `POST /api/messages/outreach` already exists for an external scheduler to call. |
| A separate "chat bot" prompt for text | Two brains would drift; the rails (confirmation, stock, do-not-call) would need duplicating. One engine keeps text and voice consistent and tested by the same suites. |
| Persist and rebuild full sessions after a restart | The engine session is not serialisable today; rebuilding it would duplicate engine internals. Messages are durable and the draft cart is stored as `NOT_PLACED`, which is enough for a prototype. |

## Trade-offs and risks

- **Single instance.** Locks and the scheduler are per process. Mitigation: documented limit; external scheduler
  endpoint; a database lock if scaled out.
- **Restart loses the live cart.** Mitigation: the cart is written as a draft when a session ends. The retailer
  can repeat the order; read-back still guards against mistakes.
- **Unsolicited messages.** Mitigations: calling hours, a 24 h cooldown, at most 3 per round, do-not-call and STOP.
  Every proactive message opens with the AI disclosure and the opt-out line.
- **Abuse of the phone endpoint.** Mitigations: device-id authentication (same as `/ws/device`), 1,000-character
  limit, 20 messages per minute per shop.

## Revisit if

- The pilot moves to real WhatsApp or SMS (add the provider adapter and template approval flow).
- More than one server instance is needed (shared lock, external scheduler).
- Text conversion data show a different cadence or cap works better.
