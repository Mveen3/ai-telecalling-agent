# ADR 0019: Text-to-speech: Bulbul v4 Flash personas, gender-aware lines, Gemini TTS for Assamese

- **Status:** Accepted, 2026-12-09 (voices chosen by the project owner). Supersedes ADR 0005 and revises ADR 0006.
- **Decision ID:** D25

## Context

The project owner listened to Sarvam's Bulbul v4 Flash personas and chose two voices:
- **Sanchita**, "a high-energy, light and bright female voice" (customer support). API id: `sanchita_en_market`.
- **Aditya**, "a persuasive, breathy and lively male voice" (sales). API id: `aditya_hi_conversational`.

The ids were taken from the playground's own voice catalogue. v4 Flash personas are recorded per language and style, but Sarvam documents that any persona accepts any of the 11 language codes.

Audition on 2026-12-09 (`scripts/tts_audition.py`, `outputs/voice/auditions/report.json`), using the production opening line through the REST API:

| Check | Result |
|---|---|
| Both personas, 10 languages (hi, en, ta, te, kn, ml, mr, gu, bn, od) | All HTTP 200 |
| Whole-line latency | p50 1.3 s (Bulbul v3: 5.8 s in the 2026-12-08 spike) |
| `as-IN` | HTTP 400 on every persona: "Please request beta access to as-IN" |
| Gemini TTS (`gemini-3.8-flash-lite-tts`, `languageCode: as-IN`) | Assamese audio returned in 3.4-4.6 s per 10 s line |

## Decision

1. **Bulbul v4 Flash with a voice chosen per call.** Two presets are in `tts.voices`; Sanchita is the default, and the console can choose either. One persona speaks every language of a call, so the voice never changes when the retailer switches language (S1). Per-language overrides go in `tts.language_overrides`, only after a native-speaker listen test.
2. **The voice sets the persona.** Its name (Sanchita or Aditya) and its grammatical gender flow into every template and the LLM prompt. Templates mark speaker-gendered words as `⟪feminine|masculine⟫`, for example Hindi "बोल ⟪रही|रहा⟫ हूँ". Words that agree with something else stay unchanged, such as "call record हो रही है", where "रही" agrees with "call".
3. **Assamese turns use Gemini TTS** until Sarvam grants `as-IN` access. After that, switch to Sarvam's Assamese personas (`kangkana_as_conversational`, `mouchumi_as_conversational`).

## Why

- **The owner's choice of voices**, and lower latency than v3: about 4x faster per whole line in our audition. Sarvam's own figure is under 250 ms to first audio when streaming.
- **One persona across languages keeps the call coherent** when the language changes mid-call. Dedicated native personas exist only for some languages; Tamil has only male personas.
- **Gemini TTS is the only option tested today that speaks Assamese** with the keys the project already has.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Bulbul v3 `priya` (previous choice) | Slower; the owner preferred the v4 voices |
| A native persona for each language | The voice would change mid-call on a language switch; no female Tamil persona |
| Azure `as-IN` voices for Assamese | Needs an Azure key (not available) |
| Indic Parler-TTS for Assamese | Gated model; too slow for live turns on the 4 GB laptop GPU |

## Voice provenance

Sarvam is an Indian company, and v4 was trained on more than 400B audio tokens of Indian speech. Sarvam makes no explicit native voice-artist statement for v4, so written confirmation from Sarvam is a pending action. Gemini TTS provenance is undocumented. Every Assamese turn is therefore flagged for a native-speaker listen test.

## Consequences

- An English or Hindi persona speaking Tamil, Telugu and other regional languages must be checked by native listeners. The audition files are ready for this.
- Bulbul v4 has no SSML, so pronunciation is handled in the text: native script, English brand names in Latin script, and numbers rendered by code.

## Revisit if

- A native-speaker listen test fails in a language: add an override.
- Sarvam enables `as-IN`.

## Related

ADR 0005 (superseded), ADR 0006 (revised), ADR 0013 (language policy)
