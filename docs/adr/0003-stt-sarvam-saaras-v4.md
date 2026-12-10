# ADR 0003: Speech-to-text: Sarvam saaras:v4 realtime

- **Status:** Accepted, 2026-12-08; amended 2026-12-09 (brand keyterms off by default; a Gemini backup for outages, ADR 0021; see the updates below)
- **Decision ID:** D03

## Context

Retailers speak Hinglish and 9 other languages, often on noisy 8 kHz phone audio, with brand names and Hindi number words.

## Decision

Sarvam `saaras:v4` realtime, `mode=codemix`, automatic language detection (`language=None`, set explicitly), up to 50 brand keyterms (off by default since 2026-12-09, see the update below), Sarvam server-side endpointing (about 300 ms silence on WebRTC; 450 ms on the hosted WebSocket call since 2026-12-09, ADR 0007).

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

## Update 2026-12-09: brand keyterms off by default

- **Change.** The hint list sent to Sarvam at connect is chosen by the environment variable `STT_KEYTERMS`: `none` (the default, no hints), `brands` (the 6 brand names Marico, Parachute, Saffola, Livon, Nihar, Set Wet) or `full` (the 21 brand and product phrases sent before this change). Code: `stt_keyterms()` in `src/telecaller/channels/dialogue_processor.py`.
- **Evidence (live runs, 2026-12-09).** With the full 21-phrase list, Sarvam returned a slice of the hint list as the transcript. Runs without hints transcribed "Livon serum 100 ml के 12 piece भेज दीजिए।" correctly. The same sentence is turn 2 of the hosted end-to-end test (`scripts/e2e_live_demo.py`, default settings, 13/13 checks), which put Livon Serum 100 ml x 12 (P012) in the cart.
- **Why the default is `none`.** Brand near-misses ("Safola", "Libon", "निहाल") are already repaired after recognition by the phonetic SKU resolver and confirm-before-commit (ADR 0009), which do not depend on hints; a hint list that can replace the retailer's words is the larger risk. Sarvam fixes the list when the socket opens, so it cannot be changed mid-call.
- **Still open.** `brands` and `full` remain available to compare brand accuracy on replayed real calls (assumption A20 in `docs/business/ASSUMPTIONS.md`). Details: `docs/design/MODEL_SELECTION.md` section 9.4.

## Update 2026-12-09: a backup for outages during a call

Sarvam STT now sits in a Pipecat `ServiceSwitcher` with a Gemini backup (`gemini-3.1-flash-lite`, one request per utterance). The first provider-health error from Sarvam (connection refused, server error, quota, rejected key) moves the call to the backup, which stays in charge for the rest of the call. The design, the measurements and the alternatives are in ADR 0021.

## Related

D08, D21, D10
