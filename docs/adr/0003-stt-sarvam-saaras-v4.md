# ADR 0003: Speech-to-text: Sarvam saaras:v4 realtime

- **Status:** Accepted, 2026-12-08
- **Decision ID:** D03

## Context

Retailers speak Hinglish and 9 other languages, often on noisy 8 kHz phone audio, with brand names and Hindi number words.

## Decision

Sarvam `saaras:v4` realtime, `mode=codemix`, automatic language detection (`language=None`, set explicitly), up to 50 brand keyterms, Sarvam server-side endpointing (about 300 ms silence on WebRTC).

## Why

- Our test (108 transcriptions, 3 voices, 3 audio conditions): language identified 36/36 in every condition, pack sizes 21/21, p50 0.46 s (`eval/spikes/results/speech_sarvam.json`).
- It covers all 10 dataset languages, including Odia and Assamese; India-hosted; Rs 0.49 per minute pay-as-you-go.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Soniox stt-rt-v6 | no Odia or Assamese (10 callable retailers); not run (no key) |
| IndicConformer or Whisper on the local 4 GB GPU | no streaming endpointing; slower; GPU shared with other work |

## Consequences

No word-level confidence, and brand near-misses and Hindi number homophones occur ("Safola", साथ for सात), so the resolver, the quantity normaliser and confirm-before-commit compensate (ADR 0009).

## Revisit if

Entity accuracy on real retailer audio falls below 85%.

## Related

D08, D21, D10
