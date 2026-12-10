# ADR 0002: Pipecat for orchestration; the dialogue engine stays outside the framework

- **Status:** Accepted, 2026-12-08
- **Decision ID:** D02

## Context

The voice call needs WebRTC transport, streaming STT/TTS services, turn handling and latency metrics; the same dialogue logic must also run in a text simulator and in offline tests.

## Decision

Use Pipecat 1.18.0 for the voice pipeline and wrap the plain-Python `DialogueEngine` in one custom `FrameProcessor` (`DialogueProcessor`).

## Why

- Pipecat ships Sarvam realtime STT and TTS services, `SmallWebRTCTransport`, interruption handling and `UserBotLatencyObserver` (verified in the installed 1.18.0 source).
- Keeping the engine framework-free lets 30 scenario tests run offline in seconds and lets the text simulator use the exact same brain.
- In a third-party benchmark Pipecat had the lowest median latency of the frameworks compared (`docs/design/MODEL_SELECTION.md` 3.5).

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Pipecat Flows for the phase machine | couples the state machine to the framework; harder to test offline |
| LiveKit Agents | needs a LiveKit server; more moving parts for a laptop demo |
| A custom asyncio pipeline | rebuilds transport, VAD and TTS streaming from scratch |

## Consequences

The processor must translate frames (transcripts in, text out, interruptions, language changes); kept small (`channels/voice_webrtc.py`).

## Revisit if

A Pipecat defect blocks the voice call for more than 2 hours.

## Related

D01, D08, D09
