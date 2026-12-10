# Text messages (SMS / WhatsApp-style channel)

The same AI assistant that makes voice calls can also hold a conversation by text. It messages a retailer when one of
the shop's products is due and in stock at its distributor. It does not wait for an answer: the retailer can reply
minutes or hours later. Each reply gets an answer right away, with the context of the conversation so far. Orders,
read-back confirmation, complaints, callbacks, do-not-call and escalation all work as they do on a call, because every
turn goes through the same `DialogueEngine` with the same rails.

Design record: [ADR 0025](../adr/0025-text-message-channel.md).

## How it works

```
OutreachScheduler (every 30 min) ──► MessagingService.outreach_round ──► planner ranking ──► send()
Console "Send message" ────────────► MessagingService.send ──────────────┐
Retailer phone / console reply ────► MessagingService.reply ─────────────┤
                                                                         ▼
                           one live engine Session per thread (channel text_msg), turns serialised per retailer,
                           run in worker threads ──► DialogueEngine.handle(sess, text) ──► reply text
                                                                         │
     TextMessage records (SQLite) ◄─────────────────────────────────────┤
     console WebSocket: message.new / message.thread ◄──────────────────┤
     retailer phone WebSocket: {"type":"message"} / {"type":"typing"} ◄──┘
```

- **Thread** = one engine session. It opens with the assistant's first message (proactive) or with the retailer's
  first message (the engine then sends no opening). A thread ends when the engine closes the session (order placed,
  refusal, callback booked, do-not-call, escalation). It also ends after 24 h without a reply; the outcome is then
  `NO_RESPONSE`, the draft cart is kept as `NOT_PLACED`, and no automatic retry is booked. The next message starts a
  new thread.
- **Identity.** A thread belongs to the shop's registered number, so the text opening does not ask "am I speaking
  with ...?". The voice call still does.
- **Records.** Each message is stored as a `TextMessage` record (`call_id` = thread id). The engine writes its usual
  `CallLog`, `Order`, `CallbackTask`, `ComplaintTicket`, `Escalation`, `DNCUpdate` and the other records, so text
  conversations appear in the console's Orders, Records, Escalations and Insights views like calls do.
- **STOP.** A bare "STOP" / "unsubscribe" / "opt out" adds the shop to the do-not-call list. Outreach then skips it,
  and the console's Send is refused with 409.
- **Engine errors.** If a turn fails, the session is closed as a system failure: a person gets an escalation with a
  callback, and the retailer gets the apology line. A message is never left unanswered.

## Outreach rules

| Rule | Default | Config |
|---|---|---|
| Round interval (first round one interval after start-up) | 30 min | `outreach_interval_min`, env `MESSAGING_OUTREACH_INTERVAL_MIN` |
| Messages per round, in planner priority order | 3 | `outreach_max_per_round`, env `MESSAGING_OUTREACH_MAX_PER_ROUND` |
| Cooldown after the last proactive message or conversation | 24 h | `outreach_cooldown_h` |
| Thread idle limit | 24 h | `idle_limit_h` |
| Scheduler on/off | on | `outreach_enabled`, env `MESSAGING_OUTREACH=off` |

A retailer is messaged only if all of the following hold:
- not on the do-not-call list;
- the planner shows at least one due SKU in stock at the retailer's mapped distributor;
- no active thread;
- not in a ring or a call;
- no completed call within the planner's call gap (2 days, `business.min_days_between_calls`);
- outside the cooldown;
- the demo clock is inside calling hours (09:00-21:00).

Replies are answered at any hour, because the retailer chose to write. A message the console sends by hand runs the
same pre-call check as a console call: a recent call or message is a warning that "Send anyway" overrides, and the
override is stored on the call log as `precall_override:<code>`.

Other limits: a message is at most 1,000 characters (`max_text_chars`). A phone may send at most 20 messages a
minute (`device_messages_per_minute`; past that, 429 with `Retry-After`).

## API

Console (Marico sign-in required):

| Method and path | Body | Returns |
|---|---|---|
| `GET /api/messages/threads` | - | list of threads, newest first |
| `GET /api/messages/threads/{id}` | - | `{thread, messages, snapshot}` |
| `POST /api/messages/send` | `{retailer_id, override}` | `{thread, message, created}`; 409 `do_not_call` / `precall_warning`, 403 `outside_calling_hours`, 404 |
| `POST /api/messages/outreach` | `{limit?}` | `{sent, skipped}` (runs one round now) |
| `POST /api/messages/threads/{id}/reply` | `{text}` | `{messages, thread, created}` (type as the retailer) |

Retailer phone (no sign-in; authenticated by the `device_id` from the `/ws/device` welcome frame, as a query
parameter or an `X-Device-Id` header):

| Method and path | Body | Returns |
|---|---|---|
| `GET /api/device/messages` | - | `{thread or null, messages, do_not_call}` (only this shop's messages) |
| `POST /api/device/messages` | `{text}` | `{messages, thread, created}` |

Thread: `{thread_id, retailer_id, retailer_name, city, language, status: active|closed, started_at, last_at, last_from,
last_text, phase, cart_total, outcome, needs_reply, origin: outreach|console|retailer}`. Optional extra fields:
`call_id, order_id, message_count, awaiting, do_not_call`. `needs_reply` is true when the thread is active and the
assistant spoke last, i.e. the conversation is waiting for the retailer.

Message: `{id, thread_id, retailer_id, from: agent|retailer, text, at, language}`.

Push events:
- Phone: `{"type":"message", message, thread}` and `{"type":"typing", thread_id, on}`.
- Console: `{"type":"message.new", thread, message}`, `{"type":"message.thread", thread}` (a thread closed by
  the idle sweep), and `records.changed` for the records the turn wrote.

## Try it locally

```bash
source .venv/bin/activate
uvicorn telecaller.web.main:app --port 8000          # outreach on; MESSAGING_OUTREACH=off to disable it
```

1. Open `http://localhost:8000/retailer` and join as R059 (Sharma Agency, Hindi). Leave the page open.
2. In the console (`http://localhost:8000/console`), open **Text messages** and send R059 a message, or press
   **Run outreach now** (`POST /api/messages/outreach`) for one outreach round.
3. The phone shows a toast and an unread badge. Open Messages and reply ("haan bhej do", then "bas", then
   "haan confirm karo"). The order appears in the console's Orders view with the channel `text_msg`.
4. Close the tab, come back later and reply again: the conversation continues where it stopped (within 24 h).

## Limits

- **Live sessions are in memory.** After a server restart the messages are still there. The next reply opens a new
  engine session for the same thread, with no opening message. The cart of the interrupted session is not restored
  (it was stored as a `NOT_PLACED` draft when the session ended).
- **The timer needs CPU (Cloud Run).** The hosted service uses Cloud Run's default request-based billing, under
  which an instance gets CPU only while a request is in progress. Every open WebSocket counts as one, so the
  30-minute outreach timer runs while a console or a retailer phone page is open, and a round can be late when no
  page is open. "Run outreach now" in the console's **Text messages** view (`POST /api/messages/outreach`) sends a
  round at once. A production deployment would call that endpoint from Cloud Scheduler, or keep CPU always
  allocated (`--no-cpu-throttling`).
- **One instance.** The per-retailer locks and the scheduler assume one server process, as the hosted demo does
  (Cloud Run, one instance). Several instances would need a shared lock (e.g. a database row lock) and one scheduler
  (e.g. Cloud Scheduler calling `POST /api/messages/outreach`).
- **No real SMS or WhatsApp.** The retailer phone page stands in for the handset. A production deployment would put
  a provider adapter (WhatsApp Business Platform template messages for the first proactive message, then session
  messages; or a DLT-registered SMS route) in front of `MessagingService.reply` and `send`.

## Tests

`tests/unit/test_messaging.py` (`test_MSG01`-`test_MSG09`): first message and thread detail; context kept across
hours and after a restart; an order placed by text, with a CallLog; do-not-call and STOP; outreach priority, cap,
cooldown, idle close, calling hours and the audited override; retailer-first threads; a phone sees only its own
shop's messages; length and rate limits; sign-in; push to the console and the phone.
