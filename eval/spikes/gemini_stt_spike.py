#!/usr/bin/env python3
"""Spike: which Gemini model should transcribe the call when Sarvam STT fails mid-call (backup STT, E45)?

Purpose
-------
Evidence for ``speech_failover.stt_model`` in ``config/settings.yaml``. Retailer-style lines (Hindi in Devanagari,
Hinglish in Latin script, English, with brands, packs and quantities) are synthesised by Sarvam Bulbul at 16 kHz,
wrapped as WAV, and sent to each candidate model with exactly the request the shipped service builds
(``telecaller.speech.gemini_stt.build_stt_request``); the answer is read with ``parse_stt_response``. Measured:
wall-clock latency per segment (what a failed-over turn adds) and whether each order entity survived.

Honesty notes
-------------
* Synthetic speech is cleaner than a shop floor; these numbers are an optimistic bound for accuracy.
* Latency is from this machine to Google's AI Studio endpoint (no Vertex, no region pinning).

Usage
-----
    .venv/bin/python eval/spikes/gemini_stt_spike.py [--models gemini-3.5-flash gemini-3.6-flash ...]
Writes eval/spikes/results/gemini_stt_backup.json. Keys come from .env and are never printed.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import statistics
import sys
import time
import wave
from datetime import datetime
from pathlib import Path

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from telecaller.speech.gemini_stt import build_stt_request, parse_stt_response  # noqa: E402
from telecaller.speech.gemini_tts import GEMINI_API_BASE  # noqa: E402

RESULTS = Path(__file__).resolve().parent / "results" / "gemini_stt_backup.json"
#: (line, entities); each entity is a tuple of acceptable spellings (digits, Devanagari or Latin).
LINES: list[tuple[str, list[tuple[str, ...]]]] = [
    ("हाँ जी, बोलिए।", [("हाँ", "हां", "haan")]),
    ("Livon serum 100 ml ke 12 piece bhej dijiye.", [("livon", "लिवॉन", "लिवोन"), ("100", "सौ"),
                                                    ("12", "बारह", "twelve")]),
    ("Parachute ke pandrah aur Saffola Gold ke paanch.", [("parachute", "पैराशूट"), ("pandrah", "पंद्रह", "15"),
                                                          ("saffola", "सफोला", "सफ़ोला"),
                                                          ("paanch", "पांच", "पाँच", "5")]),
    ("नहीं, अभी stock पूरा है, अगले हफ्ते call करना।", [("नहीं", "nahi"), ("stock", "स्टॉक")]),
    ("रुको, Saffola Gold एक लीटर के पाँच भी जोड़ दो।", [("saffola", "सफोला", "सफ़ोला"), ("पाँच", "पांच", "5"),
                                                    ("लीटर", "litre", "liter", "1 l")]),
    ("Please send twenty Set Wet gel and ten Nihar oil.", [("20", "twenty"), ("set wet",), ("10", "ten"),
                                                           ("nihar", "निहार")]),
]
DEFAULT_MODELS = [("gemini-3.5-flash", "minimal"), ("gemini-3.6-flash", "minimal"), ("gemini-3.1-flash-lite", None)]


def synthesise_wav(text: str, key: str) -> bytes:
    """Synthesise one retailer line as a 16 kHz mono WAV with a Sarvam Bulbul persona unlike the agent's voices.

    Args:
        text: The line.
        key: Sarvam API key (never printed).

    Returns:
        WAV bytes.
    """
    body = {"text": text, "target_language_code": "hi-IN", "speaker": "aditya_hi_sales", "model": "bulbul:v4-flash",
            "speech_sample_rate": 16000, "pace": 1.0}
    r = httpx.post("https://api.sarvam.ai/text-to-speech", headers={"api-subscription-key": key}, json=body, timeout=30)
    r.raise_for_status()
    wav = base64.b64decode(r.json()["audios"][0])
    with wave.open(io.BytesIO(wav)) as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1
    return wav


def entity_hits(transcript: str, entities: list[tuple[str, ...]]) -> int:
    """Count the entities that appear in the transcript in any accepted spelling.

    Args:
        transcript: The model's transcript.
        entities: Accepted spellings per entity.

    Returns:
        How many entities were found.
    """
    low = transcript.lower()
    return sum(any(form.lower() in low for form in forms) for forms in entities)


def main() -> None:
    """Run every model on every line and write the report."""
    ap = argparse.ArgumentParser(description="Gemini backup-STT spike")
    ap.add_argument("--models", nargs="*", default=None, help="model ids (thinking level 'minimal' for Flash)")
    args = ap.parse_args()
    env = dotenv_values(ROOT / ".env")
    sarvam, gemini = env.get("SARVAM_API_KEY"), env.get("GEMINI_API_KEY")
    if not sarvam or not gemini:
        sys.exit("SARVAM_API_KEY and GEMINI_API_KEY are needed in .env")
    models = [(m, None if "lite" in m else "minimal") for m in args.models] if args.models else DEFAULT_MODELS
    audio = [synthesise_wav(text, sarvam) for text, _ in LINES]
    client = httpx.Client(timeout=30, headers={"x-goog-api-key": gemini})
    report: dict = {"date": datetime.now().isoformat(timespec="seconds"), "lines": [t for t, _ in LINES],
                    "models": {}}
    for model, thinking in models:
        rows = []
        for (text, entities), wav in zip(LINES, audio, strict=True):
            t0 = time.perf_counter()
            r = client.post(f"{GEMINI_API_BASE}/models/{model}:generateContent",
                            json=build_stt_request(wav, thinking_level=thinking))
            latency = time.perf_counter() - t0
            heard = parse_stt_response(r.json()) if r.status_code == 200 else f"HTTP {r.status_code}"
            hits = entity_hits(heard, entities) if r.status_code == 200 else 0
            rows.append({"line": text, "heard": heard, "latency_s": round(latency, 3), "entities": len(entities),
                         "entities_found": hits})
            print(f"{model:24s} {latency:5.2f}s {hits}/{len(entities)}  {heard}")
        lat = sorted(row["latency_s"] for row in rows)
        report["models"][model] = {
            "thinking_level": thinking, "rows": rows,
            "latency_p50_s": round(statistics.median(lat), 3), "latency_max_s": lat[-1],
            "entities_found": sum(row["entities_found"] for row in rows),
            "entities_total": sum(row["entities"] for row in rows)}
    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    RESULTS.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    for model, summary in report["models"].items():
        print(f"SUMMARY {model}: p50 {summary['latency_p50_s']} s, max {summary['latency_max_s']} s, "
              f"entities {summary['entities_found']}/{summary['entities_total']}")
    print(f"-> {RESULTS.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
