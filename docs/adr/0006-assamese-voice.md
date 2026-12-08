# ADR 0006: Assamese voice through a second vendor

- **Status:** Accepted; depends on a user action (HF token or Azure key)
- **Decision ID:** D07

## Context

Five callable retailers prefer Assamese, and Bulbul has no Assamese voice.

## Decision

Text mode runs fully in Assamese. In voice, pre-render the fixed Assamese lines with Indic Parler-TTS; live Assamese turns use Azure `as-IN` when a key exists; otherwise the agent offers Hindi or English after the opening and flags the call for review (E36).

## Why

- Indic Parler-TTS (Apache-2.0) has documented native-speaker training data (native-speaker score for Assamese 87.36%).
- Azure's F0 tier includes 0.5M characters a month; its voice provenance is undocumented, so it is a fallback only.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| A Bengali voice reading Assamese | wrong pronunciation |
| Skip Assamese voice | breaks the language promise for 5 retailers |

## Consequences

Needs `HF_TOKEN` (gated model) or `AZURE_SPEECH_KEY`; both are optional and pending.

## Revisit if

Sarvam adds Assamese.

## Related

D06, D14
