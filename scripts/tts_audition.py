#!/usr/bin/env python3
"""Audition Sarvam Bulbul v4 Flash personas in every call language and save the audio for a listen test.

What it does
------------
For each candidate persona and each of the 11 call languages, the script synthesises the agent's real opening
line (the same template the call uses), saves a WAV file under ``outputs/voice/auditions/`` and records the HTTP
status, latency and audio length in ``outputs/voice/auditions/report.json``. A human (ideally a native speaker)
then listens and marks each language as pass/fail; the per-language voice map in ``config/settings.yaml`` is
changed only after that listen test.

Why it exists
-------------
* Bulbul v4 Flash personas are recorded per language and style (``<name>_<lang>_<style>``). Sarvam documents that
  any persona accepts any of the 11 language codes, but "personas are not equally strong in all languages", so
  cross-language use must be auditioned before production (Sarvam best-practices page, read 2026-12-09).
* Decision: audition with the production opening line rather than a generic sentence, because brand words,
  numbers and the AI disclosure are what the retailer actually hears first.

Usage
-----
    .venv/bin/python scripts/tts_audition.py                      # default candidates, all languages
    .venv/bin/python scripts/tts_audition.py --voices sanchita_en_market --langs hi-IN ta-IN

The API key is read from ``.env`` (``SARVAM_API_KEY``) and is never printed or logged.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import sys
import time
import wave
from pathlib import Path

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from telecaller.dialogue.templates import say  # noqa: E402  (path set up above)

OUT_DIR = ROOT / "outputs" / "voice" / "auditions"
TTS_URL = "https://api.sarvam.ai/text-to-speech"

LANGS = ["hi-IN", "en-IN", "ta-IN", "te-IN", "kn-IN", "ml-IN", "mr-IN", "gu-IN", "bn-IN", "od-IN", "as-IN"]

# The two personas the user picked in the Sarvam playground (2026-12-09), resolved to API ids from the
# playground's own voice catalogue: "A high-energy, light and bright female voice" (customer support) and
# "A persuasive, breathy and lively male voice" (sales).
USER_PICKS = ["sanchita_en_market", "aditya_hi_conversational"]

# Best native-language persona per language, female first (the default agent voice is female), used where a
# picked persona might sound foreign. Chosen from the catalogue by use case: customer-support or conversational
# styles over narration, ads or suspense. Tamil has only male personas; Odia has none (any persona is accepted).
NATIVE_CANDIDATES: dict[str, str] = {
    "ta-IN": "aravind_ta_ads",
    "te-IN": "pooja_te_conversation",
    "kn-IN": "chaitra_kn_conversation",
    "ml-IN": "shilpa_hi_narration",
    "mr-IN": "ritu_mr_insurance",
    "gu-IN": "pooja_gu_customer",
    "bn-IN": "roopa_bn_conversational",
    "as-IN": "kangkana_as_conversational",
}


def opening_line(lang: str) -> str:
    """Render the production opening line for a sample retailer.

    Args:
        lang: Language code such as ``"ta-IN"``.

    Returns:
        The text the agent speaks first (AI disclosure, recording notice and identity question).
    """
    return say(lang, "opening", shop="Gupta General Store", city="Lucknow")


def wav_seconds(data: bytes) -> float:
    """Return the duration of a WAV payload in seconds (0.0 when the payload is not a readable WAV).

    Args:
        data: Raw WAV bytes.

    Returns:
        Duration in seconds.
    """
    try:
        with wave.open(io.BytesIO(data)) as w:
            return w.getnframes() / float(w.getframerate())
    except (wave.Error, EOFError):
        return 0.0


def synthesise(client: httpx.Client, key: str, text: str, lang: str, speaker: str) -> dict:
    """Call the Bulbul v4 Flash REST endpoint once and save the audio.

    Args:
        client: Shared HTTP client (keep-alive).
        key: Sarvam API key (never logged).
        text: Text to speak.
        lang: Target language code.
        speaker: v4 persona id.

    Returns:
        A result row: status, latency, audio seconds, file path or error message.
    """
    body = {"text": text, "target_language_code": lang, "speaker": speaker, "model": "bulbul:v4-flash",
            "pace": 1.0, "speech_sample_rate": 24000}
    t0 = time.perf_counter()
    try:
        r = client.post(TTS_URL, headers={"api-subscription-key": key}, json=body)
    except httpx.HTTPError as exc:  # network failures are recorded, never hidden
        return {"speaker": speaker, "lang": lang, "status": None, "error": type(exc).__name__}
    dt = time.perf_counter() - t0
    row = {"speaker": speaker, "lang": lang, "status": r.status_code, "latency_s": round(dt, 3), "chars": len(text)}
    if r.status_code != 200:
        row["error"] = r.text[:300]
        return row
    audio = base64.b64decode(r.json()["audios"][0])
    path = OUT_DIR / f"{speaker}__{lang}.wav"
    path.write_bytes(audio)
    row.update(audio_s=round(wav_seconds(audio), 2), file=str(path.relative_to(ROOT)))
    return row


def main() -> None:
    """Parse arguments, run the auditions and write ``report.json`` plus a printed summary table."""
    ap = argparse.ArgumentParser(description="Bulbul v4 Flash persona audition")
    ap.add_argument("--voices", nargs="*", default=None, help="persona ids (default: user picks + native set)")
    ap.add_argument("--langs", nargs="*", default=LANGS)
    args = ap.parse_args()
    key = dotenv_values(ROOT / ".env").get("SARVAM_API_KEY") or ""
    if not key:
        sys.exit("SARVAM_API_KEY is not set in .env")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    jobs: list[tuple[str, str]] = []
    for lang in args.langs:
        native = [NATIVE_CANDIDATES[lang]] if lang in NATIVE_CANDIDATES else []
        voices = args.voices if args.voices else USER_PICKS + native
        jobs += [(v, lang) for v in voices]
    rows = []
    with httpx.Client(timeout=httpx.Timeout(30.0, connect=5.0)) as client:
        for speaker, lang in jobs:
            row = synthesise(client, key, opening_line(lang), lang, speaker)
            rows.append(row)
            print(f"{speaker:30s} {lang:6s} status={row.get('status')} {row.get('latency_s', '-')}s "
                  f"audio={row.get('audio_s', '-')}s {row.get('error', '')[:120]}", flush=True)
    # Decision: merge into the existing report keyed by (speaker, language) instead of overwriting it, so a
    # targeted re-run (one voice, one language) never erases earlier evidence.
    report_path = OUT_DIR / "report.json"
    merged: dict[tuple[str, str], dict] = {}
    if report_path.exists():
        for old in json.loads(report_path.read_text(encoding="utf-8")).get("rows", []):
            merged[(old["speaker"], old["lang"])] = old
    stamp = time.strftime("%Y-%m-%d %H:%M:%S %Z")
    for row in rows:
        merged[(row["speaker"], row["lang"])] = {**row, "run_at_local": stamp}
    report = {"model": "bulbul:v4-flash", "updated_at_local": stamp, "rows": list(merged.values()),
              "note": "Latency is a whole-line REST request from this laptop; the live call streams over WebSocket."}
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nreport -> {(OUT_DIR / 'report.json').relative_to(ROOT)}")


if __name__ == "__main__":
    main()
