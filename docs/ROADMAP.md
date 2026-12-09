# Roadmap: from prototype to 5 lakh outlets a day

## 1. Phases

| Phase | Scope | Exit criteria |
|---|---|---|
| **Prototype** (this repository) | Hosted demo on Cloud Run (the Marico console rings a retailer's phone browser; voice over WebSocket), a local WebRTC call and a text simulator, all on one engine; 11 languages scripted (full flows in Hindi, English, Tamil); SQLite; mock OMS; Marico console | 480 offline tests pass; 106 of 106 scenario tests (S1-S6, CS01-CS19 and others) pass^3; hosted flow end to end with real providers, 15/15 checks including a barge-in (local server); the Cloud Run deployment and the demo video are pending |
| **Pilot** (8-12 weeks) | 2 distributors, about 1,500 outlets, 2-3 languages, real phone calls through an Indian provider's media stream after business KYC (Section 2, "Real phone lines"), DMS/OMS integration for those distributors, human escalation desk of 2-3 people | Go criteria in `docs/IMPACT.md` section 7 |
| **Scale-up** (6-9 months) | State by state; all 10 dataset languages after native-speaker QA; self-hosted models where cheaper; 24x7 monitoring | Unit cost and quality hold at 50,000 outlets a day |
| **Production** | 5 lakh outlets a day across Marico's GT network | Section 3 capacity, Section 7 operations |

## 2. Architecture changes for production

| Component | Prototype | Production |
|---|---|---|
| Call channel | Retailer phone browser over WebSocket (Cloud Run); local WebRTC | A bidirectional media stream from an Indian telephony provider (Exotel first; see "Real phone lines" below); promotional calls from the 140xx series (Section 6); the same dialogue engine behind a telephony adapter |
| Dialogue engine | One process (one Cloud Run instance; calls and presence in memory) | Stateless engine workers behind a session store (Redis); horizontal autoscaling per calling window |
| Data | SQLite seeded from Excel | Postgres for records; near-real-time stock from distributor DMS feeds; event bus (Kafka) for orders, callbacks, escalations and demand gaps |
| OMS integration | Mock `POST /oms/v1/orders` with `Idempotency-Key` | The same contract against each distributor's DMS/OMS; an outbox with retries; delivery confirmations flow back as events |
| Models | Sarvam STT (`saaras:v4`) and TTS (Bulbul v4 Flash); LLM `gemini-3.6-flash` (Gemini API locally, Vertex AI `global` on Cloud Run) with Sarvam's LLM as a hedged fallback; Gemini TTS for Assamese | Same, with volume pricing; Gemini through Provisioned Throughput in `asia-south1` so LLM processing stays in India, or Sarvam's LLM, which costs less (`docs/IMPACT.md` section 6); optional self-hosted open models (Indic STT, `sarvam-105b` weights are Apache-2.0, Indic Parler-TTS) on a GPU fleet when it is cheaper |
| Observability | JSON turn and latency logs per voice call; live call events on the console | OpenTelemetry traces per turn; dashboards for latency p50/p95, error rates, cost per call, KPIs; alerting |
| Planner | Per window, on the as-of date | Daily plan per distributor with stock-aware ordering and scarce-stock allocation by priority |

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

## 3. Capacity for 5 lakh outlets a day

Model (base case): 65% of first attempts connect; up to 3 attempts, 50% of retries connect; 3 minutes of talk per connected call. Outlets are spread over the four calling windows in the data's proportions, with 2 lakh in 17:00-19:00.

| Window | Outlets | Dial attempts | Connected | Average concurrent AI calls | Peak concurrent (x1.3) | Telephony trunks (+20%) | Calls per second |
|---|---|---|---|---|---|---|---|
| 10:00-12:00 | 100,000 | 152,500 | 91,250 | 2,281 | 2,966 | 4,253 | 21.2 |
| 12:00-14:00 | 100,000 | 152,500 | 91,250 | 2,281 | 2,966 | 4,253 | 21.2 |
| 15:00-17:00 | 100,000 | 152,500 | 91,250 | 2,281 | 2,966 | 4,253 | 21.2 |
| 17:00-19:00 | 200,000 | 305,000 | 182,500 | 4,562 | 5,931 | 8,507 | 42.4 |
| **Day** | **500,000** | **762,500** (1.52 per outlet) | **456,250** (91.2%) | | | | |

Per 26-day month: about 1.19 crore calls and 3.56 crore AI talk minutes. Sensitivity: with 50% first-attempt connect and 4-minute calls, the day needs 9 lakh attempts and the peak rises to about 7,100 concurrent calls; with 80% connect and 2-minute calls, 6.45 lakh attempts and about 4,150 at the peak.

**Implications:** the 17:00-19:00 window drives every capacity number. The planner should spread retailers whose window allows it, and the trunk pool and model quotas are sized for that window. Provider rate limits must be raised from pay-as-you-go levels (for example, Sarvam's limits rise with Business plans).

## 4. Languages and markets

- **Now:** 11 languages scripted; speech recognition covers all 10 dataset languages; the two Bulbul v4 Flash personas returned audio in 9 Indic languages plus English in the 2026-12-09 audition; Assamese is spoken by Gemini TTS until Sarvam enables its Assamese voices (ADR 0019).
- **Next:** native-speaker review of every template and of the backchannel and opt-out word lists; dialect lexicons per region (brand pronunciations, number words); Punjabi (supported by the same STT and TTS).
- **Quality gate per language:** a language goes live only after a listen test, an audio-replay evaluation of at least 50 utterances, and pass^3 on the scenario suite in that language.

## 5. Distributor-network integration

- **Onboarding per distributor:** stock feed (at least hourly), the order endpoint, the credit-hold status, and the delivery confirmation feed.
- **Stock truth:** `available_now` uses the feed plus orders confirmed since the last snapshot, so two calls never sell the same unit.
- **Orders:** pushed with the idempotency key; a rejected order produces an escalation, never a silent loss.
- **Schemes and credit:** not offered by the agent until a governed scheme master and credit API exist; until then requests are logged and escalated.

## 6. Compliance (to be confirmed by counsel)

- **TRAI, Telecom Commercial Communications Customer Preference Regulations, Third Amendment (notified 18 Sep 2026):**
  - an AI-initiated call is an A2P call ("initiated by an application, software system, or automated platform without direct human dialling");
  - the sender must declare A2P use and its calling-line ranges to the operator in advance, otherwise calls count as unsolicited;
  - promotional calls must come from the 140xx series and are scrubbed against customer preferences;
  - operators run AI-based spam detection (UCC_Detect) with escalating action when 5 or more of a sender's numbers are flagged within 10 days.
- **Production controls:** a pre-dial gate (DND and preference scrub, consent and window check); per-number monitoring with automatic pause of flagged numbers; an A2P declaration ID and number pools per call type in configuration; complaint handling within the regulation's 7-day window.
- **Digital Personal Data Protection Rules, 2025:** notice and consent for recording and for using purchase history; purpose limitation; retention limits; telecom consent recorded separately from data-protection consent. Data stays with India-hosted processing: Sarvam for speech, and Gemini through Provisioned Throughput in `asia-south1` (the demo's Vertex AI `global` endpoint does not guarantee processing in India, so it handles synthetic data only).

## 7. Operations

- **Escalation desk:** if 3% of connected calls escalate (assumption), 5 lakh outlets a day produce about 13,700 escalations a day; at 10 minutes each that is about 285 reviewers on 8-hour shifts. High urgency within 2 working hours, normal by the next calling window, low within 2 days (configurable).
- **Live transfer:** during staffed hours, a SIP transfer to the desk with the escalation packet on screen before pick-up; out of hours, a booked callback.
- **Quality assurance:** a random 2-5% sample of calls reviewed weekly; reviewer resolutions feed new SKU aliases, edge-case tests and threshold changes (closing the loop).
- **Incident runbook:** provider outage → the fallback chains already in the prototype (LLM: hedged Sarvam; speech: Gemini takes over Sarvam STT or TTS mid-call, with a review flag), then scripted replies and automatic retries; abnormal opt-out or complaint rate → pause the affected window or number pool.

## 8. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Real-world speech accuracy below test levels | Phonetic resolver, confirm-before-commit, optional STT keyterms (off by default since a live run returned the hint list as the transcript); per-language go-live gate (Section 4) |
| Regulatory change or spam flags on calling numbers | Section 6 controls; number-pool monitoring; conservative call frequency (each outlet about every 12 days) |
| Single-vendor dependency | Provider interfaces with fallbacks; self-hosted models as a second source |
| Retailer acceptance of an AI caller | Clear disclosure, short calls, easy human hand-off, opt-out honoured at once; CSAT measured against the holdout |
| Telephony onboarding (business KYC, the A2P declaration, 140xx numbers) takes longer than planned | Start KYC and the operator declaration at pilot kick-off; rehearse with the browser ring flow meanwhile |
| Stock data latency at distributors | `available_now` with holds; distributor feed SLAs; demand-gap signals to distributors |
