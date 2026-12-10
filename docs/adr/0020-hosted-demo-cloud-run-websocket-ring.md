# ADR 0020: Hosted demo: Cloud Run, a browser "ring" and voice over WebSocket

- **Status:** Accepted, 2026-12-09 (flow proposed by the project owner). Supersedes ADR 0012 for the hosted demo and revises ADR 0014. The local WebRTC call remains available.
- **Decision ID:** D26

## Context

The demo must show an outbound call without real phone numbers: the project owner chose not to use real telephony (ADR 0012).

The owner proposed this flow:
1. The Marico user signs in on a laptop.
2. A retailer joins from a phone.
3. The console lists online retailers.
4. Pressing **Call** makes the phone ring.
5. Answering starts the conversation, and the console shows it live.

The system should run behind one public URL on Google Cloud, with Gemini on Vertex AI.

## Decision

- **One FastAPI service on Cloud Run** in `asia-south1` (`telecaller.web.main`). It serves:
  - the landing page (`/`), the console (`/console`) and the phone app (`/retailer`);
  - the existing console API and mock OMS;
  - three WebSockets: `/ws/device` (presence and ringing), `/ws/voice/{call_id}` (audio) and `/ws/console` (live feed).
- **Roles:**
  - Marico signs in with a shared passcode (`CONSOLE_PASSCODE`, an HMAC-signed HttpOnly cookie, and rate-limited attempts).
  - Retailers join without a password, as one dataset retailer.
  - Only a signed-in Marico user can ring a phone, and only after the do-not-call check.
- **Ring:**
  - The server sends a ring message carrying a single-use HMAC token.
  - Unanswered rings expire after 30 s and are logged as no-answer.
  - Decline is recorded.
- **Voice:**
  - Audio is PCM16 at 16 kHz up and 24 kHz down over the WebSocket, with `{"type":"interrupt"}` to flush playback on barge-in.
  - The server runs the same Pipecat pipeline as the local call, on `FastAPIWebsocketTransport`.
- **Deployment:**
  - One instance with session affinity.
  - Keys in Secret Manager.
  - Gemini through Vertex AI with a dedicated service account (`roles/aiplatform.user` only).
  - The script is `scripts/deploy_gcp.sh`; the guide is `docs/operations/DEPLOYMENT.md`.

## Why

- **It mirrors a real outbound call** (the agent initiates, the device rings, the retailer answers) with no KYC, number registration or telecom approval.
- **The panel sees both sides at once:** the conversation on the phone, and on the laptop the reasoning (phase, cart, order JSON, records).
- **WebSocket audio works on Cloud Run.** WebRTC media needs inbound UDP, which Cloud Run does not accept. Mobile browsers apply their own echo cancellation to the microphone.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| WebRTC (SmallWebRTC) on Cloud Run | No inbound UDP; would need a TURN relay service and its credentials |
| A managed WebRTC room service (Daily, LiveKit Cloud) | New vendor account and keys one day before the deadline |
| WebRTC on a Compute Engine VM | Needs a domain, TLS certificates and firewall rules for UDP ranges; more to operate |
| Real phone calls through a telephony provider | KYC, DLT/A2P registration and cost; not used by decision of the project owner (ADR 0012) |
| No login at all | The URL is public and every call spends API credit; anyone could start calls |

## Consequences

- Audio over TCP can jitter on a poor network. A small playback buffer absorbs it, and earphones are recommended on the phone.
- A single instance holds presence and calls in memory. Scaling out would need Memorystore and Pub/Sub.
- SQLite in `/tmp` is reset on restart. The production path is Cloud SQL behind the same repository interface.

## Revisit if

- The pilot moves to real phone lines: use the telephony adapter, and keep the engine and console unchanged.
- More than one instance is needed.

## Related

ADR 0012 (local WebRTC demo), ADR 0014 (console stack), ADR 0018 (Gemini on Vertex), `docs/operations/DEPLOYMENT.md`
