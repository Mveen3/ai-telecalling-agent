# Architecture decision records

Each record states the context, the decision, the evidence, the alternatives rejected, the consequences and when to revisit it. The decision IDs (D01-D23) match the decision table in `docs/ARCHITECTURE.md` section 2.15.

| Number | Title | Status | Decision ID |
|---|---|---|---|
| [0001](0001-cascaded-voice-pipeline.md) | Cascaded voice pipeline (STT → dialogue engine → TTS) | Accepted | D01 |
| [0002](0002-pipecat-orchestration-engine-outside-framework.md) | Pipecat for orchestration; the dialogue engine stays outside the framework | Accepted | D02 |
| [0003](0003-stt-sarvam-saaras-v4.md) | Speech-to-text: Sarvam saaras:v4 realtime | Accepted | D03 |
| [0004](0004-llm-sarvam-105b-with-fallback-chain.md) | LLM: sarvam-105b-conversations, with a fallback chain | Accepted | D04, D05 |
| [0005](0005-tts-sarvam-bulbul-v3.md) | Text-to-speech: Sarvam Bulbul v3, voice priya | Accepted | D06 |
| [0006](0006-assamese-voice.md) | Assamese voice through a second vendor | Accepted; depends on a user action (HF token or Azure key) | D07 |
| [0007](0007-turn-taking-and-barge-in.md) | Turn-taking and barge-in | Accepted | D08 |
| [0008](0008-phase-state-machine.md) | A deterministic phase state machine | Accepted | D09 |
| [0009](0009-code-rails-around-the-llm.md) | Code rails around the LLM; SKU and quantity rules | Accepted | D10, D21, D22 |
| [0010](0010-sqlite-repository.md) | SQLite (WAL) behind a repository interface | Accepted | D11 |
| [0011](0011-rules-based-recommender-golden-fixture.md) | Explainable rules for the planner and recommender, frozen as a golden fixture | Accepted | D12, D19, D20 |
| [0012](0012-webrtc-demo-channel.md) | Browser WebRTC as the demo channel | Accepted | D13 |
| [0013](0013-language-policy.md) | Language policy and detector interface | Accepted | D14 |
| [0014](0014-ops-console-stack.md) | Ops console: FastAPI plus a static page | Accepted | D15 |
| [0015](0015-project-venv.md) | A project virtual environment | Accepted | D16 |
| [0016](0016-versioned-confirmation-idempotent-oms.md) | Versioned read-back and an idempotent OMS contract | Accepted | D17 |
| [0017](0017-evaluation-judge.md) | Evaluation: deterministic pass/fail, an LLM judge only for naturalness | Accepted | D18 |
