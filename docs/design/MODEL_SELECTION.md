# Model and provider selection

Stage-by-stage choice of providers for the voice agent, with a weighted scoring matrix, the measurements taken on 2026-12-08 and 2026-12-09, and the cost per call. Decisions are recorded in `docs/design/ARCHITECTURE.md` (decision table D01-D31). **Update 2026-12-09:** the project owner chose Gemini as the main LLM (D24), Bulbul v4 Flash personas as the voices (D25) and a Cloud Run hosted demo (D26); section 9 has the new measurements. **Update 2026-12-10:** a pre-call brief from `gemini-3.1-pro-preview`, the eight-language phrasebook drafted with the same model, and Sarvam STT `stream_type` fast for faster barge-in (section 9.6). The tables below keep the 2026-12-08 evaluation as the record of how the first choice was made.

## 1. Summary

| Stage | Chosen | Fallback chain | Cost | Key evidence | Decision |
|---|---|---|---|---|---|
| Call channel | Hosted: the console rings a retailer's phone browser, voice over WebSocket on Cloud Run (D26). Local: browser WebRTC (Pipecat `SmallWebRTCTransport`). Text messages on the same engine (D31) | The console's **Text messages** view; the command-line text simulator; a telephony adapter is designed but not built | Free (Cloud Run instance while deployed) | No KYC or telecom registration; same engine as text mode | D13, D26 |
| Noise and echo | Browser echo cancellation and noise suppression; headset on demo day; an echo guard in `DialogueProcessor` drops transcripts that repeat the agent's own line | - | Free | No added latency | D08 |
| VAD and end of turn | Sarvam server VAD endpointing: 300 ms of silence on WebRTC, 450 ms on the hosted WebSocket call (section 9.4); each final transcript is one turn, gated by `DialogueProcessor` (barge-in gate, uninterruptible opening) | None built (a local Silero VAD only times turns) | Included in STT | Covers all 10 languages; Smart Turn is trained on few Indic languages | D08 |
| STT | Sarvam `saaras:v4` realtime, `codemix` mode, auto language ID, `stream_type` fast (section 9.6); brand keyterms off by default (`STT_KEYTERMS`, section 9.4) | Gemini `gemini-3.1-flash-lite`, one request per utterance, for the rest of the call after Sarvam's first connection, server, quota or key error (section 9.5) → without a Gemini key, re-prompts, then a retry | Rs 0.49/min | Language ID 36/36 incl. 8 kHz + noise [M]; p50 0.46 s [M]; backup 17/17 entities, p50 2.13 s [M] | D03, D27 |
| Language ID | Sarvam `language` + `language_confidence` behind a `LanguageDetector` interface | Unicode-script check | Included | One rule for voice and text | D14 |
| LLM | **`gemini-3.6-flash`**, thinking `minimal` (owner's decision to use Gemini, 2026-12-09; model chosen by measurement); Gemini API locally and on Cloud Run (Vertex AI optional, section 9.1) | `sarvam-105b-conversations` started in parallel after 1.2 s (hedged) → scripted safe reply + callback | USD 0.75 / 0.075 / 3.75 per 1M input / cached input / output tokens through 2026-12-31, twice that from 2027-01-01 [V]; Rs 0.84-2.34 per 3-minute call (section 5) | 22/25 tool cases, p50 0.81 s, p95 0.90 s [M] (section 9.1) | D24 |
| Pre-call brief (advisory, once per call, in the background) | **`gemini-3.1-pro-preview`**, thinking `medium` (`LLM_BRIEF_MODEL`; `off` disables it) | None needed: without a brief the call runs on the code's suggestions as before | Not in the section 5 estimate (one Pro request per call) | The strongest text model the key lists; a short JSON answer took 3.6-4.7 s with low thinking, too slow for a live turn but meant to be ready by the time identity is checked (section 9.6) | D29 |
| Spoken lines in eight languages (offline drafting) | **`gemini-3.1-pro-preview`** through `scripts/build_phrasebook.py`, every draft validated in code, 47 lines corrected by hand | Hand-written Hindi, English and Tamil; English as the last fallback | One-off | 1,130 lines; native-speaker listen test pending (section 9.6) | D25 |
| TTS | **Sarvam Bulbul v4 Flash** personas `sanchita_en_market` (female, default) / `aditya_hi_conversational` (male), chosen by the owner, streaming | Gemini TTS repeats the line and speaks the rest of the call after a Sarvam error or 4 s without audio (D27) | Rs 20 per 10K chars [V] | 31/31 OK in 10 languages, p50 1.3 s per whole line vs 5.8 s for v3 [M] | D25 |
| TTS, Assamese | **Gemini TTS** `gemini-3.8-flash-lite-tts` (`as-IN`) until Sarvam enables its Assamese personas | Without a Gemini key: the Bengali Bulbul voice reads the Assamese text, review flag `tts_fallback:as-IN->bn-IN` | USD 0.50 per 1M text input tokens and 6.00 per 1M audio output tokens through 2026-12-31, twice that from 2027-01-01 [V] | Sarvam `as-IN`: HTTP 400 "request beta access" [M]; Gemini 3.4-4.6 s per 10 s line [M] | D25 |
| Orchestration | Pipecat 1.18.0, dialogue engine kept framework-independent | Plain FastAPI WebSocket loop | Free (BSD-2) | Sarvam STT/TTS services, WebRTC transport, latency observers built in | D02 |
| Storage | SQLite (WAL) behind a repository interface | - | Free | Zero operations, transactional, swappable | D11 |
| Marico console and retailer phone app | FastAPI (`telecaller.web.main`) + WebSocket live feed + static HTML/JS, no build step | CLI text simulator | Free | One process, no build step | D15, D26 |
| Evaluation judge | Deterministic assertions decide pass/fail; Gemini (thinking `medium`) offline for naturalness | Deterministic only | Gemini list price | Same family as the agent's open turns since D24 (mitigations in ADR 0018) | D18, D24 |

Evidence labels: **[M]** measured here (`eval/spikes/results/`), **[V]** vendor-published, **[T]** third-party.

## 2. Method

Weights reflect what wins a live Indian kirana call: Indic quality 25, latency 20, cost 20, language coverage 10, open source 10, integration effort 10, reliability 5. Each candidate gets 1-5 per criterion; **weighted score = Σ(weight x score) / 5**, on a 0-100 scale. Anchors: Indic quality 5 = strong measured or benchmarked Hindi + Indic performance; latency 5 = p95 under 0.6 s for the stage; cost 5 = the cheapest credible option; coverage 5 = all 10 dataset languages; open source 5 = open weights or code under a permissive licence; integration 5 = a maintained Pipecat service; reliability 5 = no errors in our runs and a published rate limit adequate for a pilot. Scores are judgements from the evidence cited; measured evidence outranks vendor claims.

## 3. Stage matrices

These matrices record the 2026-12-08 evaluation. Where the current choice differs (LLM: D24; TTS: D25; demo channel: D26), the bold row is the 2026-12-08 choice and section 9 has the newer evidence.

### 3.1 LLM (the dialogue model behind the code rails; 2026-12-08, superseded by D24)

| Candidate | Indic (25) | Latency (20) | Cost (20) | Coverage (10) | Open (10) | Integration (10) | Reliability (5) | Score |
|---|---|---|---|---|---|---|---|---|
| **sarvam-105b-conversations** [M] | 4 | 5 | 5 | 4 | 5 | 4 | 4 | **90.0** |
| Claude Haiku 5.5 (not run, no key) [V/T] | 3 | 4 | 5 | 4 | 1 | 5 | 3 | 74.0 |
| Gemini 3.6 Flash, paid [T] (free tier [M]) | 5 | 3 | 3 | 5 | 1 | 5 | 2 | 73.0 |
| Gemini 3.1 Flash-Lite, free tier [M] | 2 | 2 | 5 | 5 | 1 | 5 | 1 | 61.0 |
| sarvam-105b, reasoning low [M] | 1 | 2 | 4 | 4 | 5 | 4 | 3 | 58.0 |

- **Initial default: Gemini 3.6 Flash; chosen on 2026-12-08: `sarvam-105b-conversations` after measurement, decided by the project owner. On 2026-12-09 the owner moved to Gemini, and a paid-tier re-run chose `gemini-3.6-flash` (section 9.1); Sarvam is now the hedged fallback.** Gemini 3.6 Flash leads third-party voice benchmarks (PhoneBench Alpha 1: 78.6%, first of 15; Pipecat Voice-Readiness: 97.1% pass, P50/P95 798/984 ms, not measured from India; https://www.pipecat.ai/benchmarks/phonebench-alpha-1, https://www.pipecat.ai/benchmarks/voice-readiness). But the project's paid key had no credit (HTTP 402), and the free tier took about 41 s per turn here.
- Sarvam's model passed 23 of 25 Hinglish/Tamil tool-calling cases at p50 0.315 s and p95 0.58 s from this laptop. It is hosted in India, its weights are Apache-2.0 (https://huggingface.co/sarvamai/sarvam-105b-1711), and it costs Rs 10 / 0.25 (cached) / 25 per million input / cached / output tokens at the introductory price valid to 2026-12-31 (https://docs.sarvam.ai/api/pricing). Its pay-as-you-go limit is 50 requests/min, ample for a pilot.
- Reasoning must stay off: `sarvam-105b` with `reasoning_effort=low` used its token budget on reasoning (8/25, p50 2.2 s).
- Claude Haiku 5.5 ($0.10 / $0.50 per million tokens; https://www.anthropic.com/claude-haiku-5-5) is a credible fallback or judge but was not run (no key).

### 3.2 STT

| Candidate | Indic (25) | Latency (20) | Cost (20) | Coverage (10) | Open (10) | Integration (10) | Reliability (5) | Score |
|---|---|---|---|---|---|---|---|---|
| **Sarvam saaras:v4 realtime** [M/T] | 4 | 4 | 4 | 5 | 1 | 5 | 4 | **78.0** |
| Soniox stt-rt-v6 (not run, no key) [V/T] | 4 | 5 | 5 | 2 | 1 | 4 | 3 | 77.0 |
| IndicConformer-600M, local (not run) [V] | 3 | 2 | 5 | 5 | 5 | 2 | 3 | 70.0 |

Sarvam wins narrowly on coverage. Soniox has word-level confidences and faster finalisation (P80 89 ms vs 177 ms, third-party) but no Odia or Assamese, which 10 of the 97 callable retailers speak (https://docs.soniox.com/stt/concepts/supported-languages). Third-party evidence for Sarvam: Saaras v3 batch is second of 33 on the Voice of India Hindi benchmark (3.69% OI-WER); Saaras v4 is fifth of 11 on SquadStack (10.84 semantic WER). Configuration (https://docs.sarvam.ai/api/api-guides-tutorials/speech-to-text/realtime-streaming): `mode=codemix`; language auto-detect set explicitly (Pipecat's default is en-IN); up to 50 keyterms can be sent, fixed when the socket opens, but since 2026-12-09 they are off by default (section 9.4); silence 300 ms on WebRTC and 450 ms on the hosted WebSocket call, with 500 ms set aside for phone lines. Sarvam returns no word-level confidence, so the code uses proxy signals (section 4.2).

### 3.3 TTS (2026-12-08; superseded by D25: Bulbul v4 Flash personas, section 9.2)

| Candidate | Indic (25) | Latency (20) | Cost (20) | Coverage (10) | Open (10) | Integration (10) | Reliability (5) | Score |
|---|---|---|---|---|---|---|---|---|
| **Sarvam Bulbul v3** [M/V] | 4 | 3 | 4 | 4 | 1 | 5 | 4 | **72.0** |
| Indic Parler-TTS, local [V] | 4 | 1 | 5 | 5 | 5 | 2 | 3 | 71.0 |
| Azure Neural (incl. `as-IN`) (not run) [V] | 3 | 3 | 5 | 5 | 1 | 4 | 4 | 71.0 |
| Sarvam Bulbul v4 Flash [V] | 3 | 3 | 5 | 4 | 1 | 5 | 3 | 70.0 |

- The **voice-provenance rule** (voices trained on native Indian speakers) is a gate, not a score. Disqualified on 2026-12-08: ElevenLabs, Cartesia, Google Chirp 3 HD and Gemini-TTS (no documented Indian training data), Kokoro (minutes of partly synthetic Hindi). Azure's provenance is "plausible but undocumented", so it was only an Assamese fallback. Exception since 2026-12-09: Gemini TTS speaks Assamese only, because Sarvam's `as-IN` is beta-gated and no other tested option speaks Assamese with the available keys (ADR 0019); its provenance remains undocumented, so a native-speaker listen test is pending.
- **Bulbul v3** (https://docs.sarvam.ai/api/getting-started/models/bulbul.md; the 2026-12-08 choice): 11 languages (10 Indic + English) with the same speaker in each, so the female voice `priya` kept one persona through a language switch. The 2026-12-08 view of Bulbul v4 Flash was: cheaper (Rs 20 per 10K characters) but no native Malayalam or Odia personas, and Tamil personas male only. The 2026-12-09 audition then found that both chosen v4 Flash personas return audio in all 10 Bulbul languages, including Malayalam and Odia (section 9.2).
- **Indic Parler-TTS** (Apache-2.0, about 0.9B parameters; https://huggingface.co/ai4bharat/indic-parler-tts) has the best-documented native-speaker data (native-speaker score for Assamese 87.36%). Its estimated real-time factor on a 4 GB laptop GPU (0.7-2x) is too slow for live turns; the 2026-12-08 plan used it for pre-rendered Assamese lines, which were not built after D25.
- **Measured (Bulbul v3, 2026-12-08):** the REST endpoint took p50 5.8 s per whole agent line, so the agent streams over WebSocket and synthesises sentence by sentence. Streaming was measured on 2026-12-09 with Bulbul v4 Flash: first agent audio 0.29 s after the phone connected (voice smoke test) and the opening's audio 0.72 s after answer (hosted end-to-end test), so fixed lines were not pre-rendered.

### 3.4 VAD and end of turn

| Candidate | Indic (25) | Latency (20) | Cost (20) | Coverage (10) | Open (10) | Integration (10) | Reliability (5) | Score |
|---|---|---|---|---|---|---|---|---|
| **Sarvam server VAD + external stop strategy** [V] | 4 | 4 | 5 | 5 | 1 | 5 | 4 | **82.0** |
| Local VAD + fixed silence timeout [V] | 2 | 3 | 5 | 4 | 5 | 5 | 4 | 74.0 |
| Local VAD + Smart Turn v3.2 [V] | 3 | 3 | 5 | 2 | 5 | 4 | 4 | 73.0 |

Smart Turn v3.2 (https://github.com/pipecat-ai/smart-turn) is not trained on Tamil, Telugu, Kannada, Malayalam, Gujarati, Odia or Assamese, and is bypassed when Sarvam's VAD endpointing is on. In Sarvam's noisy Pipecat test, 500 ms of silence cut end-of-turn from 1.85 s to 1.31 s, while stacking a second VAD cost about 0.8 s (https://docs.sarvam.ai/api/integration/pipecat-production-guide.md). Pipecat still needs a local VAD analyzer for its timing metrics, so one is attached; it never decides turns. As built, the pipeline has no LLM context aggregator, so Pipecat's user-turn strategies are not used: each final transcript from Sarvam's server VAD is one turn in `DialogueProcessor`, which applies the barge-in gate, the uninterruptible opening and the echo guard (`docs/design/ARCHITECTURE.md` section 2.6). Silence settings since 2026-12-09: 300 ms on WebRTC, 450 ms on the hosted WebSocket call (section 9.4).

### 3.5 Orchestration framework

| Candidate | Indic (25) | Latency (20) | Cost (20) | Coverage (10) | Open (10) | Integration (10) | Reliability (5) | Score |
|---|---|---|---|---|---|---|---|---|
| **Pipecat 1.18.0** (installed; source checked) | 5 | 4 | 5 | 5 | 5 | 5 | 4 | **95.0** |
| LiveKit Agents [T] | 4 | 3 | 4 | 5 | 5 | 4 | 4 | 80.0 |
| Custom asyncio loop | 3 | 3 | 5 | 5 | 5 | 1 | 2 | 71.0 |
| Vapi / Retell (managed) [T] | 3 | 3 | 2 | 3 | 1 | 3 | 4 | 53.0 |

Pipecat ships Sarvam realtime STT and TTS services, the peer-to-peer WebRTC transport, turn strategies and latency observers (https://docs.pipecat.ai/server/services/supported-services; release notes https://github.com/pipecat-ai/pipecat/releases). In the VAmoS benchmark its median latency was 1.95 s, against 2.25 s for Vapi and 2.37 s for LiveKit (a single third-party benchmark). The dialogue engine stays plain Python outside Pipecat, so text mode and offline tests use the same brain (D02).

### 3.6 Other stages (no scoring needed)

| Stage | Chosen | Rejected and why |
|---|---|---|
| Channel | 2026-12-08: browser WebRTC simulated call. Since 2026-12-09 (D26): the Marico console rings a retailer's phone browser, voice over WebSocket on Cloud Run; WebRTC kept for local calls | PSTN via Exotel/Plivo/Twilio for the prototype: KYC, a TRAI A2P declaration and cost (skipped by the project owner); WebRTC on Cloud Run: no inbound UDP |
| Storage | SQLite (WAL) | Postgres: operations overhead for a single-node prototype |
| Console | FastAPI + static HTML/JS (since 2026-12-09: landing, Marico console and retailer phone app in `telecaller.web`) | React/Next SPA: build tooling and time |
| Language ID | Vendor fields + Unicode-script tie-break | Script-only detection: an STT set to Hindi may write English in Devanagari |

## 4. Spike reports

### 4.1 LLM tool-calling spike (`eval/spikes/llm_tool_calling_spike.py`, 2026-12-08)

The Gemini rows below were run on a free-tier key; the paid-tier re-run of 2026-12-09, which chose the current model, is in section 9.1.

**Method.** 25 single-turn cases in Hinglish, Devanagari Hindi, English and Tamil, using a sales-agent system prompt and 13 tools (order line, product search, stock check, order summary, confirm, callback, last order, complaint, escalate, do-not-call, stock note, market insight, end call), with an R059 call state. Categories: order capture, order state, understanding, exceptions, language, confirmation. A case passes when the required tools are called with the right arguments, forbidden tools are not called, and the reply is in the expected script. Calls were non-streamed, from this laptop.

| Model | Pass | p50 (s) | p95 (s) | Errors | Results file |
|---|---|---|---|---|---|
| sarvam-105b-conversations | **23/25** | **0.315** | **0.58** | 0 | `eval/spikes/results/llm_sarvam-105b-conversations.json` |
| sarvam-105b (reasoning low) | 8/25 | 2.2 | - | 0 | `llm_sarvam-105b-low.json` |
| gemini-3.1-flash-lite (free tier) | 16/25 | 2.08 | 15.7 | 5 (HTTP 503 or timeout) | `llm_gemini-3.1-flash-lite.json` |
| gemini-3.6-flash (free tier; 8-case subset) | 5/8 | 41.0 | 46.0 | 2 timeouts | `llm_gemini-3.6-flash.json` |

**Failures and the code rail that handles each (D10):**
- **E51 (sarvam):** the model replied that it had noted the retailer's stock without calling `note_retailer_stock`. Handled by the *action-claim rail*: a reply that claims a state change with no matching tool call is blocked and regenerated.
- **CS05 (sarvam):** a correct tool call with an empty spoken reply. Handled by speaking the tool's `say_hint` template, which also saves a second LLM pass.
- **Across models:** expanding the retailer's product words, assuming a pack size, setting a value without asking, and re-greeting mid-call. Handled by re-resolving the SKU from the raw utterance, the `NOT_IN_UTTERANCE` check, the contradiction ledger and phase-aware prompts.

### 4.2 Sarvam speech spike (`eval/spikes/sarvam_speech_spike.py`)

**Method.** 12 order-style utterances (Hindi with English brand words, English, Tamil; spoken numbers, "box", "darjan", a self-repair, a callback time), synthesised by Bulbul v3 in 3 voices (shubh, kavya, ratan), then transcribed by `saaras:v4` (`codemix`) under 3 conditions: 16 kHz clean, 8 kHz clean, and 8 kHz with noise at 10 dB SNR. 108 transcriptions in all, scored for brand, pack and quantity.

| Condition | Brand | Pack | Quantity | Language match | STT p50 (s) |
|---|---|---|---|---|---|
| 16 kHz clean | 21/30 | 21/21 | 30/33 | 36/36 | 0.464 |
| 8 kHz clean | 21/30 | 21/21 | 29/33 | 36/36 | 0.465 |
| 8 kHz + noise (10 dB) | 22/30 | 21/21 | 28/33 | 36/36 | 0.458 |

**Misses and design response:**
- **Brand misses are near spellings:** "Safola", "Saffona", "Libon" (Livon), "निहाल" (Nihar), "Arashoot" (Parachute), "Set weight jam" (Set Wet gel). Response: a fuzzy and phonetic SKU resolver with an alias lexicon (D21). Brand keyterms in the STT session were part of the 2026-12-08 response; since 2026-12-09 they are off by default (section 9.4).
- **Quantity misses are Hindi homophones:** सात (7) heard as साथ ("with"), and बीस (20) heard as बीज ("seed"). Response: homophone sets in the quantity normaliser, a targeted question when a quantity slot holds a homophone, and digits in the read-back.
- **Text-to-speech (Bulbul v3):** REST synthesis took p50 5.8 s per whole agent line (max 7.1 s, n = 4), so streaming is mandatory.
- **Limitations:** the input audio is synthetic, from one laptop network, on small samples. Real retailer audio will be harder. An audio-replay evaluation that re-measures this on recorded calls is not built yet.

## 5. Cost per 3-minute call (stack of 2026-12-09)

Assumptions (labelled; unchanged from the 2026-12-08 estimate except where marked): a connected call lasts 3 minutes; STT streams the whole call (the socket closes after 60 s without audio, so audio keeps flowing during agent speech); 12 LLM requests per call, each with 2,000 repeated (cacheable) and 500 new input tokens and 60 output tokens; 1,500 characters of conversation synthesised live; Rs 93 per USD. **Changed:** the opening and closing are also synthesised live, because pre-rendered lines are not implemented. They add about 190 characters, so 1,690 characters in all: the opening's median is 161 characters over the 97 callable retailers (131-189), and the closing is about 30. These are the usage figures of `docs/business/IMPACT.md` section 4.1 and assumptions A14 and A24 in `docs/business/ASSUMPTIONS.md`.

Three checks on the usage assumptions:
- **LLM, per request.** The paid-tier spike measured a median of 1,744 input and 35 output tokens per request, with 0 thinking tokens at `minimal` and 0 cached tokens (`eval/spikes/results/llm_paid-gemini-3.6-flash-minimal.json`). So 2,500 input and 60 output tokens are an upper bound, and the no-caching figure is the realistic one until caching is set up.
- **LLM, per call.** With rules first (D23), most turns make no LLM request, so 12 requests per call is also an upper bound. The share of LLM turns in live calls has not been measured.
- **TTS characters.** The ten scripted sample calls in `outputs/samples/` synthesise 423-878 characters of agent speech each (median 687), below the 1,690 assumed. Live calls add repeats, clarifications and LLM answers, which have not been measured, so 1,690 is kept as a generous figure.

| Item | Gemini price through 2026-12-31 | Gemini price from 2027-01-01 |
|---|---|---|
| STT: 3 min x Rs 0.49 | Rs 1.47 | Rs 1.47 |
| LLM `gemini-3.6-flash`, with caching (none) | Rs 0.84 (Rs 2.34) | Rs 1.67 (Rs 4.69) |
| TTS, conversation: 1,500 chars x Rs 20 per 10K (Bulbul v4 Flash) | Rs 3.00 | Rs 3.00 |
| TTS, opening and closing: about 190 chars x Rs 20 per 10K | Rs 0.38 | Rs 0.38 |
| **Total** | **Rs 5.69-7.19** | **Rs 6.52-9.54** |
| Hedge, worst case (every request also sent to Sarvam) | + Rs 0.08-0.32 (Sarvam introductory price) | + Rs 0.49-0.93 (Sarvam list price) |
| Hosting (Cloud Run) | a fixed cost, not per call (below) | same |

**Prices and sources.**
- **Gemini 3.6 Flash**, Standard paid tier, per 1M tokens: USD 0.75 input, 0.075 cached input and 3.75 output (thinking included) through 2026-12-31; 1.50 / 0.15 / 7.50 from 2027-01-01 (https://ai.google.dev/gemini-api/docs/pricing, read 2026-12-09). The page also lists a context-cache storage price per token-hour. Vertex AI's page for the same model could not be read on 2026-12-09, so its price is assumed equal.
- **Sarvam:** Bulbul v4 Flash Rs 20 per 10K characters (Bulbul v3 was Rs 30), STT Rs 0.49 per minute (https://docs.sarvam.ai/api/pricing).
- **Sarvam LLM** (`sarvam-105b-conversations`, the hedge), per 1M tokens: Rs 10 input, 0.25 cached input and 25 output at the introductory price through 2026-12-31 (same page). The price after that date is not published, so the "list price" figures assume Sarvam's August 2026 list price, Rs 29.28 / 10.98 / 73.2.
- **Measured tokens.** With the spike's median token counts (1,744 in, 35 out, no caching), the LLM share is Rs 1.61 per call, or Rs 3.21 from 2027-01-01.
- **The hedge.** It starts Sarvam only when Gemini has not answered within 1.2 s. Gemini's p95 in the paid-tier test was 0.90 s, so the worst-case row above is an upper bound.
- **Hosting.** Cloud Run bills instance time per second. `scripts/deploy_gcp.sh` keeps one instance up (`--min-instances 1`, 2 vCPU, 2 GiB), so hosting is a fixed cost of keeping the demo online, not a cost per call; `MIN_INSTANCES=0` stops idle charges after the demo.

TTS is still the largest item. History: the 2026-12-08 estimate, with `sarvam-105b-conversations` as the LLM and Bulbul v3, was Rs 6.05-6.29 per call at Sarvam's introductory LLM price. With Sarvam as the LLM again, the LLM share would be Rs 0.08-0.32 per call at the introductory price, or Rs 0.49-0.93 at the August 2026 list price.

**From prototype cost to cost per connected call.** `docs/business/IMPACT.md` section 4.1 starts from these rows: its base column uses exactly the speech and LLM figures above without caching at the 2026 price (Rs 7.19), then adds telephony, other infrastructure and an escalation desk, for Rs 10.3 per connected call. Its low column assumes cached tokens and volume prices for speech, and its high column the 2027 Gemini price without caching. Cost per order and the scale model are in `docs/business/IMPACT.md` sections 4.2-4.3 and `docs/business/ROADMAP.md` section 3.

## 6. Not run (no key)

| Candidate | What its spike would test | Key needed |
|---|---|---|
| Claude Haiku 5.5 | The same 25 tool cases; latency with thinking disabled | `ANTHROPIC_API_KEY` |
| Soniox stt-rt-v6 | Entity accuracy on the same 108 clips; word-confidence usefulness | `SONIOX_API_KEY` |
| Azure Neural TTS `as-IN` | Assamese naturalness; time to first audio | `AZURE_SPEECH_KEY`, `AZURE_SPEECH_REGION` |
| Indic Parler-TTS | Assamese line quality; real-time factor on the 4 GB GPU | `HF_TOKEN` (gated model) |

The paid Gemini re-run listed here on 2026-12-08 was run on 2026-12-09 (section 9.1).

## 7. API keys

| Variable | Needed for | Status (2026-12-09) | Sign-up | Free credit or tier | Required? |
|---|---|---|---|---|---|
| `SARVAM_API_KEY` | STT, TTS, hedged LLM fallback | Set, works | https://dashboard.sarvam.ai | Rs 100 credit that does not expire (~200 STT minutes); top up Rs 1,000-2,000 for testing and the demo | **Required** for voice |
| `GEMINI_API_KEY` | Main LLM when run locally (Gemini API); Assamese TTS; offline judge | Set; the 2026-12-09 re-run used a billed key (paid tier). Cloud Run uses the same key from Secret Manager by default; `GEMINI_BACKEND=vertex` uses the service account instead | https://aistudio.google.com/apikey | Free tier: 20 requests per model per day, too few for testing | Optional (without it, Sarvam becomes the only LLM) |
| `HF_TOKEN` | Indic Parler-TTS (Assamese lines) | Not set; not used since D25 (Gemini TTS speaks Assamese) | https://huggingface.co/ai4bharat/indic-parler-tts (accept the terms), then a read token | Free | Not needed |
| `AZURE_SPEECH_KEY`, `AZURE_SPEECH_REGION` | Live Assamese TTS | Not set; not used since D25 | https://portal.azure.com (Speech resource) | F0 tier: 0.5M characters a month (https://azure.microsoft.com/en-us/pricing/details/speech/) | Not needed |
| `ANTHROPIC_API_KEY` | Alternative fallback LLM or judge | Not set | https://console.anthropic.com | No free tier ($5 minimum) | Optional |
| `SONIOX_API_KEY` | Standby STT | Not set | https://console.soniox.com | - | Optional |
| `EXOTEL_*` | Telephony adapter (P2) | Not set | - | - | Not needed: no real phone lines in the prototype, because Indian numbers need KYC of a registered business (`docs/business/ROADMAP.md` section 2) |

Hosted demo: `CONSOLE_PASSCODE` and `SESSION_SECRET` protect the Marico console. On Cloud Run, `scripts/deploy_gcp.sh` copies them and the Sarvam key (and the Gemini key, when present) from `.env` into Secret Manager without printing them (`docs/operations/DEPLOYMENT.md`). `STT_KEYTERMS` (`none`, `brands` or `full`) is an optional setting, not a key.

## 8. Risks and revisit triggers

| Risk | Mitigation | Revisit if |
|---|---|---|
| Sarvam is the only speech vendor (STT and TTS): an outage stops voice calls | Gemini takes over STT or TTS mid-call (D27); the LLM no longer depends on one vendor (Gemini primary, Sarvam hedge); text messages; demo video as backup | Sarvam error rate > 1% in rehearsals |
| Credit runs out mid-demo | Top-up before rehearsals; `scripts/preflight.py --online` checks the keys and makes live Sarvam and Gemini calls | - |
| Streaming TTS too slow | Sentence-level streaming and short turns (pre-rendered lines and fillers are designed, not built). Measured 2026-12-09: first reply audio 0.59-0.72 s after the end of speech in the hosted end-to-end test | Tool-turn p95 > 3.5 s in live calls |
| Real audio is harder than synthetic clips | Phonetic resolver, homophone sets, confirm before commit; keyterms available through `STT_KEYTERMS` but off by default after a live failure (section 9.4) | Entity accuracy on real audio < 85% |
| The LLM misbehaves on unseen cases | Rules first (D23), so most turns never reach the LLM; code rails; scripted LLM in tests; pass^k evaluation | Pass rate < 90% on the full evaluation |
| Gemini's price doubles on 2027-01-01 | The LLM share becomes Rs 1.67-4.69 per 3-minute call at 12 requests (section 5); rules first keeps the real request count lower; Sarvam (Rs 0.08-0.32 at its introductory price) remains a drop-in alternative | A pilot measures an LLM cost above Rs 2 per call (per-call cost is not logged yet) |
| Gemini (through the Gemini API) is not guaranteed to process in India | Synthetic data only in the demo. Before real data, one of two routes (`docs/business/ROADMAP.md` section 2, ADR 0018): Vertex AI in `asia-south1`, where `gemini-3.5-flash` answered pay-as-you-go on 2026-12-10 (21/25, p50 1.14 s; Google's pages list Flash there under Provisioned Throughput, so confirm the residency terms first); or Sarvam's India-hosted LLM, today's hedge, as the main LLM | Real retailer data enters the system |

## 9. Update 2026-12-09: Gemini as the main LLM, Bulbul v4 Flash voices

**Decisions by the project owner:**
- Gemini for every LLM use except speech.
- The Bulbul v4 Flash voices Sanchita and Aditya, picked in Sarvam's playground. Their API ids were resolved from the playground's own voice catalogue.
- Speech-to-text stays on `saaras:v4`, Sarvam's latest Saaras model. There is no "flash" variant for speech-to-text.

### 9.1 Gemini measurements (Gemini API, from the development laptop)

| Check | Result |
|---|---|
| Models available to the key | Gemini 3.5 / 3.6 / 3.7 / 3.8 Flash, 3.5 / 3.1 Flash-Lite, Pro, TTS (3.8 Flash and Flash-Lite TTS), live and native-audio models |
| `thinkingLevel: minimal` | Accepted by `gemini-3.6-flash` and `gemini-3.5-flash-lite`; HTTP 400 on `gemini-3.7-flash` and `gemini-3.8-flash` (`low` is their floor) [M] |
| Latency of short probes | 0.8-7.5 s, with HTTP 503 "high demand" on 3.8 Flash and timeouts on `gemini-flash-latest` [M] |
| 25-case tool-calling test, free-tier key (first attempt) | Invalid: most requests returned HTTP 429 "requests per day limit exceeded on **Free Tier**" (limit 20 per model per day) [M] |

**Paid-tier re-run (2026-12-09, Gemini API from the development laptop, 25 cases each, same harness as section 4.1):**

| Model (thinking level) | Passed | p50 | p95 | Notes |
|---|---|---|---|---|
| **`gemini-3.6-flash` (minimal)** | **22/25** | **0.81 s** | **0.90 s** | Chosen: best pass rate with sub-second p95 |
| `gemini-3.5-flash` (minimal) | 22/25 | 0.86 s | 1.14 s | Same score, slower tail |
| `gemini-3.1-flash-lite` | 20/25 | 0.68 s | 0.91 s | |
| `gemini-3.5-flash-lite` | 19/25 | 0.60 s | 0.77 s | Fastest Gemini, weakest score |
| `gemini-3.7-flash` (low) | 21/25 | 3.05 s | 4.40 s | `minimal` not supported, too slow for voice |
| `gemini-3.8-flash` (low) | 20/25 | 2.94 s | 5.01 s | `minimal` not supported, too slow for voice |
| `sarvam-105b-conversations` (same session) | 20/25 | 0.29 s | 0.35 s | Hedged fallback (23/25 on 2026-12-08) |

Every model failed the two "language" cases of this harness (an English switch and a Tamil order), where the reply's script is checked strictly. In the product, language switching is decided by code (D14) and spoken through templates, not by the LLM, so these cases do not gate the choice.

**Decision:** `gemini-3.6-flash` with `thinkingLevel: minimal` is the primary (`llm.primary`). Its p95 of 0.90 s sits under the 1.2 s hedge, so Sarvam is only started when Gemini is unusually slow.

**Gemini API or Vertex AI for the hosted service (2026-12-10).** Google's model-location pages (read 2026-12-09) list Standard pay-as-you-go Gemini Flash only on the `global` endpoint and the `us`/`eu` multi-regions, and in `asia-south1` (Mumbai) only some Flash models, through Provisioned Throughput. Measured on the project itself, Vertex AI answered `gemini-3.6-flash` with HTTP 404 ("not found or your project does not have access") in all eight locations probed (`global`, `us`, `eu`, `asia-south1`, `asia-southeast1`, `asia-northeast1`, `us-central1`, `europe-west4`), while `gemini-3.5-flash` answered pay-as-you-go in `global`, `us`, `eu`, `asia-south1`, `asia-southeast1` and `asia-northeast1`. The same 25-case harness, run from the development laptop in India:

| Route and model (minimal) | Passed | p50 | p95 | Notes |
|---|---|---|---|---|
| **Gemini API, `gemini-3.6-flash`** | **22/25** | **0.78 s** | **1.02 s** | Chosen for Cloud Run (`GEMINI_BACKEND=ai_studio`) |
| Gemini API, `gemini-3.5-flash` | 22/25 | 0.82 s | 0.98 s | |
| Vertex AI `asia-southeast1` (Singapore), `gemini-3.5-flash` | 21/25 | 1.05 s | 1.34 s | Best Vertex route; the `vertex` default |
| Vertex AI `asia-south1` (Mumbai), `gemini-3.5-flash` | 21/25 | 1.14 s | 1.44 s | Most direct route to processing in India |
| Vertex AI `global`, `gemini-3.5-flash` | 21/25 | 1.19 s | 9.81 s | Long tail (max 50 s) would trip the 1.2 s hedge |

Results: `eval/spikes/results/llm_r2-*.json` and `llm_vertex-*.json`. The Gemini API is both the most accurate and about 0.3 s faster per open turn than the best Vertex route, so the hosted service uses it, with the key in Secret Manager; `GEMINI_BACKEND=vertex` switches back to keyless service-account access (ADR 0018, amendment). Neither route guarantees processing in India, so the hosted demo handles synthetic data only; the routes to processing in India are in `docs/business/ROADMAP.md` section 2.

### 9.2 Bulbul v4 Flash audition (`scripts/tts_audition.py`)

The test used the production opening line (AI disclosure, recording notice and identity question) through the REST API. Results are in `outputs/voice/auditions/report.json`, and the WAV files are kept for listen tests.

| Persona | Languages returning audio | Whole-line latency (p50) |
|---|---|---|
| `sanchita_en_market` (Sanchita, female, "high-energy, light and bright") | hi, en, ta, te, kn, ml, mr, gu, bn, od | 1.3 s across all 31 OK requests |
| `aditya_hi_conversational` (Aditya, male, "persuasive, breathy and lively") | same 10 languages | (included above) |
| Native personas for comparison (`aravind_ta_ads`, `pooja_te_conversation`, `chaitra_kn_conversation`, `shilpa_hi_narration`, `ritu_mr_insurance`, `pooja_gu_customer`, `roopa_bn_conversational`) | their own language | (included above) |
| Any persona with `as-IN` (incl. `kangkana_as_conversational`) | HTTP 400 "Please request beta access to as-IN" | - |
| Gemini TTS `gemini-3.8-flash-lite-tts` / `gemini-3.8-flash-tts`, `as-IN` | Assamese audio | 3.4 s / 4.6 s per 10 s line |

Bulbul v3 took p50 5.8 s per whole line in the 2026-12-08 speech spike, so v4 Flash is about 4x faster here. The vendor quotes under 250 ms to first audio when streaming.

### 9.3 What still needs people

- **Native-speaker listen tests** of each language with the chosen persona. Any failure goes into `tts.language_overrides`.
- **Written confirmation from Sarvam** of v4 voice provenance.
- Sarvam beta access for `as-IN` (optional), after which Assamese moves to Sarvam's Assamese personas.

### 9.4 Speech-to-text keyterms and end-of-turn silence (2026-12-09)

| Setting | Before | Now | Evidence |
|---|---|---|---|
| Brand keyterms (`STT_KEYTERMS`) | The full list of 21 brand and product phrases sent at connect | `none` by default; `brands` (6 brand names) and `full` (21 phrases) remain available | In a live run with the full 21-phrase list, Sarvam returned a slice of the hint list as the transcript. Runs without hints transcribed "Livon serum 100 ml के 12 piece भेज दीजिए।" correctly. Brand near-misses ("Safola", "Libon", section 4.2) are repaired by the phonetic SKU resolver (D21), which does not depend on hints |
| End-of-turn silence, hosted call over WebSocket (`endpointing.silence_ms_ws`) | 300 ms | 450 ms | At 300 ms, Sarvam split "Haan ji, boliye" at the comma into two turns, and the second fragment arrived after the reply had started. The hosted end-to-end test at 450 ms measured first reply audio 0.59 s and 0.72 s after the end of speech (`docs/design/ARCHITECTURE.md` section 2.9) |
| End-of-turn silence, local WebRTC call (`endpointing.silence_ms_webrtc`) | 300 ms | 300 ms (unchanged) | - |

The barge-in gate also ignores a short trailing fragment such as "Boliye." while the agent speaks (`test_E33_barge_in_gate_needs_content_or_an_interrupt_word`), so a split that still happens cannot cut the reply off.

### 9.5 Backup speech-to-text for a Sarvam outage (2026-12-09)

`eval/spikes/gemini_stt_spike.py` sends six retailer-style lines (Hindi in Devanagari, Hinglish in Latin script, English; 17 order entities: brands, packs and quantities), synthesised by Sarvam Bulbul at 16 kHz, to each candidate with exactly the request the shipped `GeminiSTTService` builds (inline WAV, JSON schema `{"text": ...}`, temperature 0). Results: `eval/spikes/results/gemini_stt_backup.json` [M].

| Model (thinking) | Entities kept | Latency per utterance, p50 (max) | Notes |
|---|---|---|---|
| **`gemini-3.1-flash-lite`** (default) | **17/17** | 2.13 s (2.41 s) | Brand names in Latin script, Hinglish kept as spoken, no artefacts. Chosen |
| `gemini-3.5-flash` (`minimal`) | 17/17 | 1.96 s (2.21 s) | Brand names written in Devanagari ("पैराशूट", "सफोला गोल्ड"); the phonetic resolver can read them, but the transcript no longer matches the spoken script |
| `gemini-3.6-flash` (`minimal`) | 16/17 | 1.61 s (1.90 s) | In one line it dropped "Please send 20" (losing the quantity) and wrote a "00:00" timestamp in their place |

An earlier run with a shorter prompt showed the same timestamp artefact; the shipped prompt asks for the words only, and the parser strips a leading zero timestamp. A live check through the shipped service returned "Parachute ke 15 aur Saffola Gold ke 5" in 2.2 s. Synthetic speech is cleaner than a shop floor, so these figures are an upper bound for accuracy (assumption A23). The trade-off is latency: a failed-over turn waits for the whole utterance and one request, about 1.5-2 s more than Sarvam's streaming finals. Decision record: `docs/adr/0021-speech-failover.md`.

### 9.6 Update 2026-12-10: pre-call brief, phrasebook drafting, faster partial transcripts

| Use | Model or setting | Why | Evidence and limits |
|---|---|---|---|
| Pre-call brief (D29, ADR 0023) | `gemini-3.1-pro-preview`, thinking `medium`, one request per call or message thread, started in the background when the call starts, cached for 6 hours per retailer; `LLM_BRIEF_MODEL` overrides the model, `off` disables it | The strongest Gemini text model the key lists, used where its latency does not matter: a Pro-class reply took 3.6-4.7 s for a one-line JSON answer with low thinking (`src/telecaller/dialogue/brief.py`), too slow for a live turn but meant to be ready within the 10-15 s of the opening and identity check. Live turns stay on `gemini-3.6-flash` (section 9.1) | Code validates the brief: its lead product must be one of the code's candidates, and a sentence with a number not in the facts is dropped. The brief only advises; it never changes the cart. Its cost per call is not in the section 5 estimate. A pinned model id is used, not the `gemini-pro-latest` alias, so the model cannot change between rehearsal and demo |
| Phrasebook drafting (offline, `scripts/build_phrasebook.py`) | `gemini-3.1-pro-preview` (the script picks the newest Pro model available) | Every agent line in Telugu, Kannada, Malayalam, Marathi, Gujarati, Bengali, Odia and Assamese, in the register of a sales rep, instead of English fallbacks | 1,130 lines (140-142 per language). Each draft is checked in code (placeholders equal to the English line's, well-formed `⟪f\|m⟫` markers, target script, ASCII digits, length at most about 1.6 times the longer of the English and Hindi lines) and re-asked on failure; none is pending. 47 lines were corrected by hand. A native-speaker listen test is still pending, including how the voices speak numbers written as digits |
| Sarvam realtime STT `stream_type` (D08, ADR 0007) | `fast` (`STT_STREAM_TYPE=balanced` restores Sarvam's default) | Partial transcripts come about every 0.5 s, so barge-in can be decided on words sooner | Probe on synthesised retailer lines (16 kHz, `codemix`): first partial with words 0.56-1.04 s after the retailer starts with `fast`, 1.06-2.02 s with `balanced`; final transcripts identical in 12 of 12 utterances. Live hosted-flow test: barge-in stop 0.61 s on a local server and 0.55 s on Cloud Run (2.06-2.28 s before) |
