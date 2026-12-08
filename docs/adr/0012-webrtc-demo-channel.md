# ADR 0012: Browser WebRTC as the demo channel

- **Status:** Superseded on 2026-12-09 by ADR 0020 for the hosted demo; the local WebRTC call remains available. Previously: Accepted, 2026-12-08 (decided by the project owner)
- **Decision ID:** D13

## Context

The demo needs a live two-way voice call without telecom KYC, registration or real phone numbers.

## Decision

A simulated outbound call in the browser over Pipecat's `SmallWebRTCTransport`; a telephony adapter (CPaaS media streams) is designed for the pilot but not built.

## Why

- No KYC, A2P declaration or calling-number registration; runs on a laptop; the same engine as production.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Exotel, Plivo or Twilio for the demo | KYC, TRAI A2P declaration, cost and lead time |

## Consequences

Telephony audio (8 kHz) is tested with resampled clips in the speech test, not live.

## Revisit if

Pilot phase.

## Related

D01, D02
