# Model and provider selection

Stage-by-stage choice of providers for the voice agent, with a weighted scoring matrix, the measurements taken on 2026-12-08 and 2026-12-09, and the cost per call. Decisions are recorded in `docs/ARCHITECTURE.md` (decision table D01-D26). **Update 2026-12-09:** the project owner chose Gemini as the main LLM (D24), Bulbul v4 Flash personas as the voices (D25) and a Cloud Run hosted demo (D26); section 9 has the new measurements. The tables below keep the 2026-12-08 evaluation as the record of how the first choice was made.

## 1. Summary

| Stage | Chosen | Fallback chain | Cost | Key evidence | Decision |
|---|---|---|---|---|---|
| Call channel | Hosted: the console rings a retailer's phone browser, voice over WebSocket on Cloud Run (D26). Local: browser WebRTC (Pipecat `SmallWebRTCTransport`) | Text simulator; telephony adapter (stub) | Free (Cloud Run instance while deployed) | No KYC or telecom registration; same engine as text mode | D13, D26 |
| Noise and echo | Browser echo cancellation and noise suppression; headset on demo day | - | Free | No added latency | - |
| VAD and end of turn | Sarvam server VAD endpointing + Pipecat `ExternalUserTurnStopStrategy` | Local VAD + silence timeout | Included in STT | Covers all 10 languages; Smart Turn is trained on few Indic languages | D08 |
| STT | Sarvam `saaras:v4` realtime, `codemix` mode, auto language ID | Sarvam REST per turn → apology + callback | Rs 0.49/min | Language ID 36/36 incl. 8 kHz + noise [M]; p50 0.46 s [M] | D03 |
| Language ID | Sarvam `language` + `language_confidence` behind a `LanguageDetector` interface | Unicode-script check | Included | One rule for voice and text | D14 |
| LLM | **`gemini-3.6-flash`**, thinking `minimal` (owner's decision to use Gemini, 2026-12-09; model chosen by measurement); Gemini API locally, Vertex AI on Cloud Run | `sarvam-105b-conversations` started in parallel after 1.2 s (hedged) → scripted safe reply + callback | Gemini Flash list price per token; under Rs 1 per call at our token counts | 22/25 tool cases, p50 0.81 s, p95 0.90 s [M] (section 9.1) | D24 |
| TTS | **Sarvam Bulbul v4 Flash** personas `sanchita_en_market` (female, default) / `aditya_hi_conversational` (male), chosen by the owner, streaming | HTTP TTS → pre-rendered lines | Rs 20 per 10K chars [V] | 31/31 OK in 10 languages, p50 1.3 s per whole line vs 5.8 s for v3 [M] | D25 |
| TTS, Assamese | **Gemini TTS** `gemini-3.8-flash-lite-tts` (`as-IN`) until Sarvam enables its Assamese personas | review flag when no Gemini key | Gemini TTS list price | Sarvam `as-IN`: HTTP 400 "request beta access" [M]; Gemini 3.4-4.6 s per 10 s line [M] | D25 |
| Orchestration | Pipecat 1.18.0, dialogue engine kept framework-independent | Plain FastAPI WebSocket loop | Free (BSD-2) | Sarvam STT/TTS services, WebRTC transport, latency observers built in | D02 |
| Storage | SQLite (WAL) behind a repository interface | - | Free | Zero operations, transactional, swappable | D11 |
| Ops console | FastAPI + WebSocket + static HTML/JS | CLI views | Free | One process, no build step | D15 |
| Evaluation judge | Deterministic assertions decide pass/fail; Gemini (thinking `medium`) offline for naturalness | Deterministic only | Gemini list price | Same family as the agent's open turns since D24 (mitigations in ADR 0018) | D18, D24 |

Evidence labels: **[M]** measured here (`eval/spikes/results/`), **[V]** vendor-published, **[T]** third-party.

## 2. Method

Weights reflect what wins a live Indian kirana call: Indic quality 25, latency 20, cost 20, language coverage 10, open source 10, integration effort 10, reliability 5. Each candidate gets 1-5 per criterion; **weighted score = Σ(weight x score) / 5**, on a 0-100 scale. Anchors: Indic quality 5 = strong measured or benchmarked Hindi + Indic performance; latency 5 = p95 under 0.6 s for the stage; cost 5 = the cheapest credible option; coverage 5 = all 10 dataset languages; open source 5 = open weights or code under a permissive licence; integration 5 = a maintained Pipecat service; reliability 5 = no errors in our runs and a published rate limit adequate for a pilot. Scores are judgements from the evidence cited; measured evidence outranks vendor claims.

## 3. Stage matrices

### 3.1 LLM (the dialogue model behind the code rails)

| Candidate | Indic (25) | Latency (20) | Cost (20) | Coverage (10) | Open (10) | Integration (10) | Reliability (5) | Score |
|---|---|---|---|---|---|---|---|---|
| **sarvam-105b-conversations** [M] | 4 | 5 | 5 | 4 | 5 | 4 | 4 | **90.0** |
| Claude Haiku 5.5 (not run, no key) [V/T] | 3 | 4 | 5 | 4 | 1 | 5 | 3 | 74.0 |
| Gemini 3.6 Flash, paid [T] (free tier [M]) | 5 | 3 | 3 | 5 | 1 | 5 | 2 | 73.0 |
| Gemini 3.1 Flash-Lite, free tier [M] | 2 | 2 | 5 | 5 | 1 | 5 | 1 | 61.0 |
| sarvam-105b, reasoning low [M] | 1 | 2 | 4 | 4 | 5 | 4 | 3 | 58.0 |

- **Initial default: Gemini 3.6 Flash; chosen: `sarvam-105b-conversations` after measurement, decided by the project owner.** Gemini 3.6 Flash leads third-party voice benchmarks (PhoneBench Alpha 1: 78.6%, first of 15; Pipecat Voice-Readiness: 97.1% pass, P50/P95 798/984 ms, not measured from India; https://www.pipecat.ai/benchmarks/phonebench-alpha-1, https://www.pipecat.ai/benchmarks/voice-readiness). But the project's paid key had no credit (HTTP 402), and the free tier took about 41 s per turn here.
- Sarvam's model passed 23 of 25 Hinglish/Tamil tool-calling cases at p50 0.315 s and p95 0.58 s from this laptop. It is hosted in India, its weights are Apache-2.0 (https://huggingface.co/sarvamai/sarvam-105b-1711), and it costs Rs 10 / 0.25 (cached) / 25 per million input / cached / output tokens at the introductory price valid to 2026-12-31 (https://docs.sarvam.ai/api/pricing). Its pay-as-you-go limit is 50 requests/min, ample for a pilot.
- Reasoning must stay off: `sarvam-105b` with `reasoning_effort=low` used its token budget on reasoning (8/25, p50 2.2 s).
- Claude Haiku 5.5 ($0.10 / $0.50 per million tokens; https://www.anthropic.com/claude-haiku-5-5) is a credible fallback or judge but was not run (no key).

### 3.2 STT

| Candidate | Indic (25) | Latency (20) | Cost (20) | Coverage (10) | Open (10) | Integration (10) | Reliability (5) | Score |
|---|---|---|---|---|---|---|---|---|
| **Sarvam saaras:v4 realtime** [M/T] | 4 | 4 | 4 | 5 | 1 | 5 | 4 | **78.0** |
| Soniox stt-rt-v6 (not run, no key) [V/T] | 4 | 5 | 5 | 2 | 1 | 4 | 3 | 77.0 |
| IndicConformer-600M, local (not run) [V] | 3 | 2 | 5 | 5 | 5 | 2 | 3 | 70.0 |

Sarvam wins narrowly on coverage. Soniox has word-level confidences and faster finalisation (P80 89 ms vs 177 ms, third-party) but no Odia or Assamese, which 10 of the 97 callable retailers speak (https://docs.soniox.com/stt/concepts/supported-languages). Third-party evidence for Sarvam: Saaras v3 batch is second of 33 on the Voice of India Hindi benchmark (3.69% OI-WER); Saaras v4 is fifth of 11 on SquadStack (10.84 semantic WER). Configuration (https://docs.sarvam.ai/api/api-guides-tutorials/speech-to-text/realtime-streaming): `mode=codemix`; language auto-detect set explicitly (Pipecat's default is en-IN); up to 50 brand keyterms, fixed when the socket opens; silence about 300 ms on WebRTC and 500 ms on phone lines. Sarvam returns no word-level confidence, so the code uses proxy signals (section 4.2).

### 3.3 TTS

| Candidate | Indic (25) | Latency (20) | Cost (20) | Coverage (10) | Open (10) | Integration (10) | Reliability (5) | Score |
|---|---|---|---|---|---|---|---|---|
| **Sarvam Bulbul v3** [M/V] | 4 | 3 | 4 | 4 | 1 | 5 | 4 | **72.0** |
| Indic Parler-TTS, local [V] | 4 | 1 | 5 | 5 | 5 | 2 | 3 | 71.0 |
| Azure Neural (incl. `as-IN`) (not run) [V] | 3 | 3 | 5 | 5 | 1 | 4 | 4 | 71.0 |
| Sarvam Bulbul v4 Flash [V] | 3 | 3 | 5 | 4 | 1 | 5 | 3 | 70.0 |

- The **voice-provenance rule** (voices trained on native Indian speakers) is a gate, not a score. Disqualified: ElevenLabs, Cartesia, Google Chirp 3 HD and Gemini-TTS (no documented Indian training data), Kokoro (minutes of partly synthetic Hindi). Azure's provenance is "plausible but undocumented", so it is only an Assamese fallback.
- **Bulbul v3** (https://docs.sarvam.ai/api/getting-started/models/bulbul.md): 11 languages (10 Indic + English) with the same speaker in each, so the female voice `priya` keeps one persona through a language switch. Bulbul v4 Flash is cheaper (Rs 20 per 10K characters) but has no Malayalam or Odia personas, and its Tamil personas are male only.
- **Indic Parler-TTS** (Apache-2.0, about 0.9B parameters; https://huggingface.co/ai4bharat/indic-parler-tts) has the best-documented native-speaker data (native-speaker score for Assamese 87.36%). Its estimated real-time factor on a 4 GB laptop GPU (0.7-2x) is too slow for live turns, so it pre-renders fixed Assamese lines.
- **Measured:** the REST endpoint took p50 5.8 s per whole agent line, so the agent must stream over WebSocket, synthesise sentence by sentence and pre-render fixed lines. Streaming time-to-first-audio is measured in milestone M5.

### 3.4 VAD and end of turn

| Candidate | Indic (25) | Latency (20) | Cost (20) | Coverage (10) | Open (10) | Integration (10) | Reliability (5) | Score |
|---|---|---|---|---|---|---|---|---|
| **Sarvam server VAD + external stop strategy** [V] | 4 | 4 | 5 | 5 | 1 | 5 | 4 | **82.0** |
| Local VAD + fixed silence timeout [V] | 2 | 3 | 5 | 4 | 5 | 5 | 4 | 74.0 |
| Local VAD + Smart Turn v3.2 [V] | 3 | 3 | 5 | 2 | 5 | 4 | 4 | 73.0 |

Smart Turn v3.2 (https://github.com/pipecat-ai/smart-turn) is not trained on Tamil, Telugu, Kannada, Malayalam, Gujarati, Odia or Assamese, and is bypassed when Sarvam's VAD endpointing is on. In Sarvam's noisy Pipecat test, 500 ms of silence cut end-of-turn from 1.85 s to 1.31 s, while stacking a second VAD cost about 0.8 s (https://docs.sarvam.ai/api/integration/pipecat-production-guide.md). Pipecat still needs a local VAD analyzer for its timing metrics, so one is attached; it never decides turns.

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
| Channel | Browser WebRTC simulated call; HTTPS share link later | PSTN via Exotel/Plivo/Twilio for the prototype: KYC, a TRAI A2P declaration and cost (skipped by the project owner) |
| Storage | SQLite (WAL) | Postgres: operations overhead for a single-node prototype |
| Console | FastAPI + static HTML/JS | React/Next SPA: build tooling and time |
| Language ID | Vendor fields + Unicode-script tie-break | Script-only detection: an STT set to Hindi may write English in Devanagari |

## 4. Spike reports

### 4.1 LLM tool-calling spike (`eval/spikes/llm_tool_calling_spike.py`)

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
- **Brand misses are near spellings:** "Safola", "Saffona", "Libon" (Livon), "निहाल" (Nihar), "Arashoot" (Parachute), "Set weight jam" (Set Wet gel). Response: brand keyterms in the STT session plus a fuzzy and phonetic SKU resolver with a pronunciation lexicon (D21).
- **Quantity misses are Hindi homophones:** सात (7) heard as साथ ("with"), and बीस (20) heard as बीज ("seed"). Response: homophone sets in the quantity normaliser, a targeted question when a quantity slot holds a homophone, and digits in the read-back.
- **Text-to-speech:** REST synthesis took p50 5.8 s per whole agent line (max 7.1 s, n = 4), so streaming is mandatory.
- **Limitations:** the input audio is synthetic, from one laptop network, on small samples. Real retailer audio will be harder; the audio-replay evaluation (milestone M7) re-measures this.

## 5. Cost per 3-minute call

Assumptions (labelled): STT streams the whole call (the socket closes after 60 s without audio, so audio keeps flowing during agent speech); 12 LLM requests per call, each with 2,000 cached + 500 fresh input tokens and 60 output tokens; 1,500 characters synthesised live (greeting, disclosure and closing are pre-rendered).

| Item | Introductory LLM price (to 2026-12-31) | List LLM price |
|---|---|---|
| STT: 3 min x Rs 0.49 | Rs 1.47 | Rs 1.47 |
| LLM, with caching (none) | Rs 0.08 (Rs 0.32) | Rs 0.49 (Rs 0.93) |
| TTS: 1,500 chars x Rs 30 per 10K | Rs 4.50 | Rs 4.50 |
| **Total** | **Rs 6.05-6.29** | **Rs 6.46-6.90** |
| Same call with Gemini 3.6 Flash as the LLM | Rs 6.81 (2026 price) | Rs 7.64 (2027 price) |

TTS dominates the cost. Bulbul v4 Flash (Rs 20 per 10K characters) would save Rs 1.50 per call if native-speaker listen tests pass; a revisit trigger, not a launch choice. Cost per order and the scale model are in `docs/IMPACT.md` and `docs/ROADMAP.md` (planned).

## 6. Not run (no key)

| Candidate | What its spike would test | Key needed |
|---|---|---|
| Claude Haiku 5.5 | The same 25 tool cases; latency with thinking disabled | `ANTHROPIC_API_KEY` |
| Soniox stt-rt-v6 | Entity accuracy on the same 108 clips; word-confidence usefulness | `SONIOX_API_KEY` |
| Azure Neural TTS `as-IN` | Assamese naturalness; time to first audio | `AZURE_SPEECH_KEY`, `AZURE_SPEECH_REGION` |
| Indic Parler-TTS | Assamese line quality; real-time factor on the 4 GB GPU | `HF_TOKEN` (gated model) |
| Gemini 3.6 Flash, paid | The full 25 cases on a paid key | `GEMINI_API_KEY` with billing |

## 7. API keys

| Variable | Needed for | Status (2026-12-08) | Sign-up | Free credit or tier | Required? |
|---|---|---|---|---|---|
| `SARVAM_API_KEY` | STT, LLM, TTS | Set, works | https://dashboard.sarvam.ai | Rs 100 credit that does not expire (~200 STT minutes); top up Rs 1,000-2,000 for testing and the demo | **Required** |
| `GEMINI_API_KEY` | LLM fallback; offline judge | Set, free tier (slow; prompts may be used by Google, so synthetic data only) | https://aistudio.google.com/apikey | Free tier | Optional |
| `HF_TOKEN` | Indic Parler-TTS (Assamese lines) | Not set | https://huggingface.co/ai4bharat/indic-parler-tts (accept the terms), then a read token | Free | Optional |
| `AZURE_SPEECH_KEY`, `AZURE_SPEECH_REGION` | Live Assamese TTS | Not set | https://portal.azure.com (Speech resource) | F0 tier: 0.5M characters a month (https://azure.microsoft.com/en-us/pricing/details/speech/) | Optional |
| `ANTHROPIC_API_KEY` | Alternative fallback LLM or judge | Not set | https://console.anthropic.com | No free tier ($5 minimum) | Optional |
| `SONIOX_API_KEY` | Standby STT | Not set | https://console.soniox.com | - | Optional |
| `EXOTEL_*` | Telephony adapter (P2) | Not set | - | - | Not needed (channel skipped) |

## 8. Risks and revisit triggers

| Risk | Mitigation | Revisit if |
|---|---|---|
| One vendor (Sarvam) for STT, LLM and TTS: an outage stops voice calls | LLM fallback to Gemini; scripted safe reply; text simulator; demo video as backup | Sarvam error rate > 1% in rehearsals |
| Credit runs out mid-demo | Top-up before rehearsals; preflight check of the balance | - |
| Streaming TTS too slow | Sentence-level synthesis, pre-rendered lines, short turns, fillers | Tool-turn p95 > 3.5 s in M5 |
| Real audio is harder than synthetic clips | Keyterms, phonetic resolver, homophone sets, confirm before commit | Entity accuracy on real audio < 85% |
| Sarvam LLM misbehaves on unseen cases | Code rails; scripted LLM in tests; pass^k evaluation | Pass rate < 90% on the full evaluation |
| Introductory LLM price ends 2026-12-31 | List price still keeps the LLM under Rs 1 per call | - |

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

**Vertex AI region.** Google's model pages (read 2026-12-09) list Standard pay-as-you-go Gemini Flash on the `global` endpoint and the `us`/`eu` multi-regions only. `asia-south1` (Mumbai) is listed for Provisioned Throughput and ML processing. The Cloud Run service therefore runs in Mumbai and calls Vertex AI at `global` by default (`VERTEX_LOCATION`).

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
- Measured latency from Cloud Run in Mumbai to Vertex AI `global` after deployment (`scripts/e2e_live_demo.py --base-url ...`).
