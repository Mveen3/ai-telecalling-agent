# Roadmap: from prototype to 5 lakh outlets a day

Each section separates what this repository has built (**Built**) from what production needs (**Roadmap**). Numbers for 5 lakh outlets a day are estimates from stated assumptions, not measurements.

## 1. Phases

| Phase | Scope | Exit criteria |
|---|---|---|
| **Prototype** (this repository) | Hosted demo on Cloud Run (the Marico console rings a retailer's phone browser; voice over WebSocket), text messages to the same phone (proactive outreach and replies at any time), a local WebRTC call and a command-line text simulator, all on one engine; every line native in 11 languages (Hindi, English and Tamil written by hand and tested end to end; eight drafted by Gemini, pending a native listen test); do-not-call admin with an audit trail; an advisory pre-call brief; SQLite; mock OMS; Marico console. One instance, at most 3 concurrent calls, every call started from the console | 1,429 offline tests pass; 270 of 270 scenario tests (S1-S6, CS01-CS19 and others) pass^3; hosted flow end to end with real providers, 15/15 checks including a barge-in that stops the agent in 0.61 s (local server); deployed on Cloud Run (2026-12-10): the same flow passed 15/15 checks against the hosted service (warm: replies 0.69-0.80 s after the end of speech, barge-in stop 0.55 s); the demo video is pending |
| **Pilot** (8-12 weeks) | 2 distributors, about 1,500 outlets, 2-3 languages, real phone calls through an Indian provider's media stream after business KYC (Section 2, "Real phone lines"), a first dialer and scheduler, DMS/OMS integration for those distributors, human escalation desk of 2-3 people | Go criteria in `docs/business/IMPACT.md` section 7 |
| **Scale-up** (6-9 months) | State by state; all 10 dataset languages after native-speaker QA; provider capacity contracts; self-hosted models where cheaper; 24x7 monitoring | Unit cost and quality hold at 50,000 outlets a day |
| **Production** | 5 lakh outlets a day across Marico's GT network | Section 3 capacity, Section 7 operations, Section 8 security |

## 2. Architecture changes for production

**Built (prototype facts):** one Cloud Run instance running one process; at most 3 calls ringing or in progress at once (`web.max_concurrent_calls: 3` in `config/settings.yaml`, because the thread pools that run engine turns and the hedged LLM request are sized for a demo); SQLite in the instance's temporary file system, seeded from the workbook at start; presence, ring tokens and live-call state in memory. Every call starts from a click in the Marico console. The planner's ranked list per window and the `CallbackTask` records (callbacks the retailer asked for, and retries after a dropped or silent call) are stored and displayed, but nothing dials them.

| Component | Built | Roadmap |
|---|---|---|
| Call channel | Retailer phone browser over WebSocket (Cloud Run); local WebRTC; command-line text simulator. The telephony adapter is a stub | A bidirectional media stream from an Indian telephony provider (Exotel first; see "Real phone lines" below); promotional calls from the 140xx series (Section 6); the same dialogue engine behind the telephony adapter |
| Text channel | Text threads to the joined phone page over WebSocket, on the same engine (channel `text_msg`); outreach every 30 minutes from an in-process timer (top 3 by planner priority, calling hours, 24 h cooldown, never do-not-call shops); STOP opts out (`docs/design/MESSAGING.md`) | A WhatsApp Business Platform adapter (a verified business, a registered number, pre-approved templates for the first proactive message, then session messages) in front of the same `MessagingService`; a DLT-registered SMS route only for one-way reorder nudges (ADR 0025); outreach driven by the scheduler service below instead of an in-process timer |
| Dialer and scheduler | None. The planner ranks outlets per window on the as-of date; a person starts each call | A scheduler service that builds the daily plan per distributor and window from fresh stock and call history (recent calls, due callbacks, complaint follow-ups), adds retries 30 minutes apart inside the outlet's window, paces dialling to the channel pool and each number's calls-per-second limit, and runs a pre-dial gate before every attempt: do-not-call list, DND and preference scrub, consent, calling hours and window |
| Call workers | One process holds every call's audio pipeline and dialogue state | Sticky per-call workers: a call's audio pipeline and dialogue state stay on one worker for the whole call (media cannot move between processes mid-call); a per-worker call cap set by load tests; workers autoscale per calling window |
| Shared state | In memory on the single instance: online phones, rings, live calls, console events, the login limiter | Redis for presence, ring tokens, the live-call registry, rate limits and event fan-out to consoles, so every worker and console sees the same state; runtime opt-outs written to the database first and honoured by every worker |
| Data | SQLite seeded from the Excel workbook. Stock holds are checked and written in one transaction, and confirmation re-checks every line in the transaction that stores the order (ADR 0010) | Postgres for records; stock reservations as rows under the same check-and-write rule; near-real-time stock from distributor DMS feeds with a snapshot version; one batched stock read per call; an event bus (Pub/Sub or Kafka) for orders, callbacks, escalations and demand gaps |
| OMS integration | A confirmed order is validated against the order contract and acknowledged in process (`POST /oms/v1/orders` semantics, `Idempotency-Key`); the mock OMS route accepts the same contract from outside | An outbox row written in the same transaction as the confirmed order, and a sender that posts it to each distributor's DMS/OMS with retries and the idempotency key; a rejected order produces an escalation; delivery confirmations flow back as events |
| Models | Sarvam STT (`saaras:v4`) and TTS (Bulbul v4 Flash); LLM `gemini-3.6-flash` (through the Gemini API, locally and on Cloud Run) with Sarvam's LLM as a hedged fallback; Gemini TTS for Assamese; Gemini speech as backup when Sarvam fails | Capacity contracts sized for the peak in Section 3 (speech sessions and LLM requests); LLM processing in India (below); optional self-hosted open models (Indic STT, `sarvam-105b` weights are Apache-2.0, Indic Parler-TTS) on a GPU fleet when benchmarks show they are cheaper at the same quality |
| Observability | JSON turn and latency logs per voice call; live call events on the console | OpenTelemetry traces per turn; dashboards for latency p50/p95, error rates, cost per call and KPIs; a per-call cost log; alerting |
| Planner | Ranked list per window on the fixed demo clock (data as of 2026-11-20), recomputed on request; its cost grows with the number of retailers | A nightly feature job (due ratios, penetration, peer groups, priorities) so the work per call stays constant; scarce-stock allocation by priority |

**LLM processing in India (Roadmap).** The hosted demo calls Gemini through the Gemini API, which does not guarantee processing in India; that is why it handles synthetic data only. It was chosen over Vertex AI by measurement (ADR 0018, amendment): Vertex AI refused `gemini-3.6-flash` for the project in every location probed, and its best route for `gemini-3.5-flash` (Singapore) was about 0.3 s slower per open turn. Google's model-location pages (December 2026) list Flash in `asia-south1` (Mumbai) only through Provisioned Throughput, a fixed commitment bought for a term and billed whether or not it is used (`docs/business/IMPACT.md` section 4.4), yet `gemini-3.5-flash` answered pay-as-you-go requests there on 2026-12-10 (21/25, p50 1.14 s). So keeping LLM processing in India means one of:
- moving to Vertex AI in `asia-south1` (`GEMINI_BACKEND=vertex VERTEX_LOCATION=asia-south1`, one redeploy), after confirming the data-residency terms with Google and choosing pay-as-you-go or Provisioned Throughput; or
- making Sarvam's India-hosted LLM, today's hedge, the main LLM (it also costs less: `docs/business/IMPACT.md` section 6), with an enterprise rate limit sized for Section 3.

### Real phone lines (first pilot step)

The prototype uses no phone numbers. Indian providers give Indian numbers only after KYC of a registered business, which this prototype does not have, so the demo rings a phone browser instead (decision of 2026-12-09). The engine, the console and the records stay the same when a phone line replaces the browser.

| Provider | India-to-India calling | Source |
|---|---|---|
| Exotel | Indian numbers and domestic calls; integration guides for Pipecat and Sarvam. Its Voicebot applet streams call audio over WebSocket and is enabled by Exotel support | https://docs.exotel.com/exotel-agentstream/voicebot-applet ; https://docs.pipecat.ai/pipecat/telephony/exotel-websockets |
| Plivo | Indian numbers only for a registered Indian entity (Certificate of Incorporation and GST), with an India data region | https://www.plivo.com/docs/voice/concepts/india-calling.md |
| Twilio | Its India voice guidelines mark domestic India-to-India calls as not supported | https://www.twilio.com/en-us/guidelines/in/voice |

Steps for the pilot:
1. Marico, or its calling partner, completes the provider's business KYC (Exotel first) and asks Exotel support to enable the Voicebot applet.
2. A telephony adapter connects the provider's WebSocket audio to the existing Pipecat pipeline in place of the browser socket. The 500 ms end-of-turn silence for phone lines is already in `config/settings.yaml` (`endpointing.silence_ms_phone`).
3. Under the 2026 amendment of TRAI's TCCCPR (Section 6), an AI-initiated call is an A2P call: production calls need the A2P declaration to the operator and a declared 140xx number range.
4. A first scheduler dials the pilot's daily plan, due callbacks and retries through the pre-dial gate (the table above).

## 3. Capacity for 5 lakh outlets a day (Roadmap estimate)

**Model (base case; every input is an assumption except the window shares):**
- 65% of first attempts connect, 50% of retries connect; at most 3 attempts per outlet, each retry 30 minutes after an unanswered ring (`retry_gap_min: 30` in `config/settings.yaml`), and every attempt inside the outlet's 2-hour preferred window.
- 3 minutes of talk per connected call, 15 seconds of setup, 30 seconds of ringing for an unanswered attempt.
- Outlets split over the calling windows in the workbook's proportions: 12%, 29%, 19% and 40% of the 100 retailers prefer 10:00-12:00, 12:00-14:00, 15:00-17:00 and 17:00-19:00.
- For a third attempt to finish inside the window, first attempts must start in its first 56 minutes (120 - 2 x (30 + 0.5) - 3). The model spreads them evenly over those minutes and counts calls in progress minute by minute.

| Window | Outlets | Dial attempts | Connected | Peak concurrent AI calls | Peak telephony channels (with 20% headroom) | Peak new calls per second |
|---|---|---|---|---|---|---|
| 10:00-12:00 | 60,000 | 91,500 | 54,750 | about 2,650 | about 3,150 (3,800) | 24 |
| 12:00-14:00 | 145,000 | 221,125 | 132,313 | about 6,400 | about 7,600 (9,150) | 58 |
| 15:00-17:00 | 95,000 | 144,875 | 86,688 | about 4,200 | about 5,000 (6,000) | 38 |
| 17:00-19:00 | 200,000 | 305,000 | 182,500 | **about 8,840** | **about 10,500 (12,600)** | **80** |
| **Day** | **500,000** | **762,500** (about 1.5 per outlet) | **456,250** (91%) | | | |

Per 26-day month: about 1.19 crore connected calls and 3.56 crore AI talk minutes.

**The retry trade-off.** Keeping every retry inside the window squeezes first attempts into its first 56 minutes, so first and second attempts overlap and the 17:00-19:00 peak reaches about 8,800 concurrent calls. Spreading first attempts over the whole window lowers that peak to about 4,560 concurrent calls (about 6,540 channels with headroom, 42 calls per second), but retries for outlets first called late fall outside the window: only about 82% of outlets are then reached inside their window, against 91% above, and the rest move to another day or a less preferred time. The scheduler has to choose between these, and can move outlets whose preferences allow it out of 17:00-19:00.

**Sensitivity (same retry rule):** with 50% first-attempt connect, 40% on retries and 4-minute calls, the day needs 9 lakh attempts, reaches 82% of outlets, and the 17:00-19:00 peak rises to about 10,200 concurrent calls (about 14,700 channels with headroom, 91 calls per second). With 80% / 55% and 2-minute calls: 6.45 lakh attempts, 96% reached, a peak of about 6,400 calls (about 9,200 channels with headroom, 70 calls per second).

**Provider demand at the 17:00-19:00 peak (base case) against published limits:**

| Resource | Demand | Published limit | What it means |
|---|---|---|---|
| Speech-to-text sessions | about 2,950 opened a minute (one per connected call); about 8,800 open at once | Sarvam realtime STT and TTS: 150 requests a minute pay-as-you-go, 4,000 on the Business plan; concurrent-stream limits are not published | Pay-as-you-go is about 20x short. Business covers the session opens if its limit applies to each service separately (not stated), but about 8,800 simultaneous streams need a written concurrency agreement or self-hosted speech-to-text |
| Text-to-speech sockets | about 2,950-5,900 opened a minute (one per call, plus one each time the retailer barges in, as the current Pipecat service reconnects) | Same Sarvam limits | Above the Business limit at one barge-in per call: needs a negotiated limit, persistent sockets across barge-ins, or self-hosted TTS |
| LLM requests | up to about 35,400 a minute at 12 requests per call (an upper bound: rules answer most turns); about 11,800 at 4 per call | Sarvam LLM: 50 a minute pay-as-you-go, 2,000 on Business. Gemini pay-as-you-go (Gemini API or Vertex AI): shared capacity with no reservation; the Gemini API returned HTTP 503 "high demand" in testing (`docs/design/MODEL_SELECTION.md` section 9.1) | The Sarvam hedge covers about 6-17% of peak demand, so it cannot absorb a Gemini slowdown at scale. The main LLM needs reserved capacity (Provisioned Throughput) or an enterprise quota sized for the peak, and the fallback needs its own quota |
| Telephony | about 12,600 channels and 80 new calls a second | Provider defaults are far lower and are raised per account | Split across several providers and carriers with per-number pacing (`docs/business/IMPACT.md` section 4.4) |

**Implications:** the 17:00-19:00 window drives every capacity number. The scheduler should spread outlets whose windows allow it, and the channel pool, speech contracts and LLM capacity are sized for that window. These limits are commercial agreements to put in place during the scale-up phase, not code changes.

## 4. Languages and markets

- **Built:** every spoken line native in 11 languages: Hindi, English and Tamil written by hand, with full flows tested end to end; Bengali, Gujarati, Kannada, Malayalam, Marathi, Odia, Telugu and Assamese drafted by Gemini 3.1 Pro into a checked phrasebook (1,130 lines; placeholders, gender markers and length validated by code; 47 lines corrected by hand), pending a native-speaker listen test, numbers included (they are sent as digits and read by Sarvam's own text processing); speech recognition covers all 10 dataset languages; the two Bulbul v4 Flash personas returned audio in 9 Indic languages plus English in the 2026-12-09 audition; Assamese is spoken by Gemini TTS until Sarvam enables its Assamese voices (ADR 0019).
- **Roadmap:** native-speaker review of every template (the eight drafted languages first, with the spoken numbers) and of the backchannel and opt-out word lists; dialect lexicons per region (brand pronunciations, number words); Punjabi (supported by the same STT and TTS).
- **Quality gate per language:** a language goes live only after a listen test, an audio-replay evaluation of at least 50 utterances, and pass^3 on the scenario suite in that language.

## 5. Distributor-network integration

- **Onboarding per distributor (Roadmap):** stock feed (at least hourly), the order endpoint, the credit-hold status, and the delivery confirmation feed.
- **Stock truth:** Built: `available_now` is the workbook stock minus confirmed orders and other calls' active holds; holds are checked and written in one transaction, and confirmation re-checks every line in the transaction that stores the order, so two calls cannot sell the same unit (ADR 0010). Roadmap: the distributor feed's latest snapshot minus orders confirmed since that snapshot, with the same check-and-write rule in Postgres.
- **Orders (Roadmap):** pushed through the outbox with the idempotency key; a rejected order produces an escalation, never a silent loss.
- **Schemes and credit:** not offered by the agent until a governed scheme master and credit API exist; until then requests are logged and escalated.

## 6. Compliance (to be confirmed by counsel)

- **TRAI, Telecom Commercial Communications Customer Preference Regulations, Third Amendment (notified 18 Sep 2026):**
  - an AI-initiated call is an A2P call ("initiated by an application, software system, or automated platform without direct human dialling");
  - the sender must declare A2P use and its calling-line ranges to the operator in advance, otherwise calls count as unsolicited;
  - promotional calls must come from the 140xx series and are scrubbed against customer preferences;
  - operators run AI-based spam detection (UCC_Detect) with escalating action when 5 or more of a sender's numbers are flagged within 10 days.
- **Production controls (Roadmap):** the scheduler's pre-dial gate (DND and preference scrub, consent and window check); per-number monitoring with automatic pause of flagged numbers; an A2P declaration ID and number pools per call type in configuration; complaint handling within the regulation's 7-day window; written or digital confirmation of callbacks.
- **Digital Personal Data Protection Rules, 2025:** notice and consent for recording and for using purchase history (Built: the opening gives the recording notice and stores a consent record per call; purchase history is spoken only after identity is verified); purpose limitation; retention limits (Section 8); telecom consent recorded separately from data-protection consent. Personal data should be processed in India: Sarvam (speech and its LLM) is India-hosted, while the demo's Gemini (through the Gemini API) is not guaranteed to be, so the demo handles synthetic data only. For real retailer data, the LLM options are in Section 2 ("LLM processing in India").

## 7. Operations (Roadmap)

- **Escalation desk:** if 3% of connected calls escalate (assumption), 5 lakh outlets a day produce about 13,700 escalations a day; at 10 minutes each that is about 285 reviewers on 8-hour shifts (its cost is in `docs/business/IMPACT.md` section 4.1). High urgency within 2 working hours, normal by the next calling window, low within 2 days (configurable). Built: the escalation packet, queue and SLA due times in the Marico console.
- **Live transfer:** during staffed hours, a SIP transfer to the desk with the escalation packet on screen before pick-up; out of hours, a booked callback.
- **Quality assurance:** a random 2-5% sample of calls reviewed weekly; reviewer resolutions feed new SKU aliases, edge-case tests and threshold changes (closing the loop).
- **Incident runbook:** provider outage → the fallback chains already in the prototype (LLM: hedged Sarvam; speech: Gemini takes over Sarvam STT or TTS mid-call, with a review flag), then scripted replies and a booked retry that the scheduler dials; abnormal opt-out or complaint rate → pause the affected window or number pool.

## 8. Security

| Area | Built in the prototype | Needed for production |
|---|---|---|
| Secrets | Keys live only in `.env` on a laptop (git-ignored, never logged) and in Secret Manager on Cloud Run, readable only by the service's own service account. The Gemini API key is one of those secrets (Vertex AI with the service account and no key is one setting away, ADR 0018). The container runs as a non-root user and holds no keys | The same per environment, with key rotation, access reviews and separate keys for test and production |
| Access control | One shared console passcode, exchanged for a signed, HttpOnly session cookie (12 hours; `Secure` over HTTPS); 10 wrong passcodes block that client for 10 minutes; a ring token is signed, single-use and expires with the ring. The retailer page is public by design (anyone can join as a dataset retailer), and so are the API documentation pages (schema only, no data) | Single sign-on with roles (desk reviewer, supervisor, administrator) and a per-user audit trail; server-side sessions that end at logout; retailers reached only over the phone network, so no public join page; API documentation pages off; an Origin check on every state-changing request |
| Encryption in transit | HTTPS and secure WebSockets through Cloud Run's front end; TLS to every provider API | The same, plus TLS or SRTP on the telephony leg |
| Encryption at rest | The hosted demo keeps SQLite in the instance's in-memory file system, so records disappear when the instance stops; only synthetic data is processed | Postgres and an object store for recordings, encrypted at rest (Google-managed or customer-managed keys), encrypted backups, logged access |
| Retention | None needed: synthetic data, and the demo database is re-seeded at every start | Retention periods per record type (recordings, transcripts, orders, consent records), set with counsel under the DPDP Rules 2025, with automatic deletion; phone numbers masked in logs; data-processing agreements with every provider |

## 9. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Real-world speech accuracy below test levels | Phonetic resolver, confirm-before-commit, optional STT keyterms (off by default since a live run returned the hint list as the transcript); per-language go-live gate (Section 4) |
| Provider capacity at the 17:00-19:00 peak (speech streams, LLM requests, channels) | Contracts and reserved capacity sized for Section 3 before scale-up; self-hosted speech as a second source; the scheduler spreads outlets out of the peak |
| Regulatory change or spam flags on calling numbers | Section 6 controls; number-pool monitoring; conservative call frequency (each outlet about every 12 calling days) |
| Single-vendor dependency | Provider interfaces with fallbacks; self-hosted models as a second source |
| Retailer acceptance of an AI caller | Clear disclosure, short calls, easy human hand-off, opt-out honoured at once; CSAT measured against the holdout |
| Telephony onboarding (business KYC, the A2P declaration, 140xx numbers) takes longer than planned | Start KYC and the operator declaration at pilot kick-off; rehearse with the browser ring flow meanwhile |
| Stock data latency at distributors | `available_now` with holds; distributor feed SLAs; demand-gap signals to distributors |
