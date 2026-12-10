# Architecture decision records

Each record states the context, the decision, the evidence, the alternatives rejected, the consequences and when to revisit it. The decision IDs (D01-D31) match the decision table in `docs/design/ARCHITECTURE.md` section 2.15 (hosted demo: section 2.16).

| Number | Title | Status | Decision ID |
|---|---|---|---|
| [0001](0001-cascaded-voice-pipeline.md) | Cascaded voice pipeline (STT → dialogue engine → TTS) | Accepted | D01 |
| [0002](0002-pipecat-orchestration-engine-outside-framework.md) | Pipecat for orchestration; the dialogue engine stays outside the framework | Accepted | D02 |
| [0003](0003-stt-sarvam-saaras-v4.md) | Speech-to-text: Sarvam saaras:v4 realtime | Accepted; amended 2026-12-09 (brand keyterms off by default; Gemini backup in 0021) | D03 |
| [0004](0004-llm-sarvam-105b-with-fallback-chain.md) | LLM: sarvam-105b-conversations, with a fallback chain | Superseded by 0018 (Sarvam is now the hedged fallback) | D04, D05 |
| [0005](0005-tts-sarvam-bulbul-v3.md) | Text-to-speech: Sarvam Bulbul v3, voice priya | Superseded by 0019 | D06 |
| [0006](0006-assamese-voice.md) | Assamese voice through a second vendor | Revised by 0019 (Gemini TTS until Sarvam enables as-IN) | D07 |
| [0007](0007-turn-taking-and-barge-in.md) | Turn-taking and barge-in | Accepted; amended 2026-12-09 (as built: barge-in gate, uninterruptible opening, echo guard, 450 ms on the hosted call) and 2026-12-10 (barge-in on partial transcripts, `stream_type` fast: the agent stops in 0.55-0.61 s) | D08 |
| [0008](0008-phase-state-machine.md) | A deterministic phase state machine | Accepted | D09 |
| [0009](0009-code-rails-around-the-llm.md) | Code rails around the LLM; SKU and quantity rules | Accepted | D10, D21, D22 |
| [0010](0010-sqlite-repository.md) | SQLite (WAL) behind a repository interface | Accepted | D11 |
| [0011](0011-rules-based-recommender-golden-fixture.md) | Explainable rules for the planner and recommender, frozen as a golden fixture | Accepted | D12, D19, D20 |
| [0012](0012-webrtc-demo-channel.md) | Browser WebRTC as the demo channel | Superseded by 0020 for the hosted demo (kept for local use) | D13 |
| [0013](0013-language-policy.md) | Language policy and detector interface | Accepted | D14 |
| [0014](0014-ops-console-stack.md) | Ops console: FastAPI plus a static page | Accepted | D15 |
| [0015](0015-project-venv.md) | A project virtual environment | Accepted | D16 |
| [0016](0016-versioned-confirmation-idempotent-oms.md) | Versioned read-back and an idempotent OMS contract | Accepted | D17 |
| [0017](0017-evaluation-judge.md) | Evaluation: deterministic pass/fail, an LLM judge only for naturalness | Accepted | D18 |
| [0018](0018-llm-gemini-primary-hedged-sarvam.md) | LLM: Gemini Flash as the main LLM, with Sarvam as a hedged fallback | Accepted | D24 |
| [0019](0019-tts-bulbul-v4-flash-personas.md) | Text-to-speech: Bulbul v4 Flash personas, gender-aware lines, Gemini TTS for Assamese | Accepted | D25 |
| [0020](0020-hosted-demo-cloud-run-websocket-ring.md) | Hosted demo: Cloud Run, a browser "ring" and voice over WebSocket | Accepted | D26 |
| [0021](0021-speech-failover.md) | Speech failover: Gemini takes over when Sarvam speech fails during a call | Accepted | D27 |
| [0022](0022-silence-drops-and-precall-checks.md) | Silence, dropped calls and pre-call checks | Accepted | D28 |
| [0023](0023-llm-understanding-context-pack-and-brief.md) | LLM understanding for high-stakes turns, a context pack and a pre-call brief | Accepted | D29 |
| [0024](0024-retailer-requested-callbacks-at-any-hour.md) | Callbacks at the hour the retailer asks for | Accepted | D30 |
| [0025](0025-text-message-channel.md) | Text message channel: proactive messages, replies answered at any hour | Accepted | D31 |
