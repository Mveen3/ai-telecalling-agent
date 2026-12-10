#!/usr/bin/env python3
"""Spike: Sarvam STT (saaras:v4) accuracy on order phrases, and Bulbul v3 TTS latency.

Purpose
-------
Evidence for the STT and TTS choices (docs/design/MODEL_SELECTION.md). Two parts:

1. **STT round trip.** Retailer-style order phrases (Hindi in Devanagari with Latin brand
   words, English, Tamil; numbers spoken as words, unit traps, a self-repair) are
   synthesised with three *different* Bulbul voices, then transcribed by saaras:v4 in
   ``codemix`` mode under three conditions: 16 kHz clean, 8 kHz clean (phone band) and
   8 kHz with added noise (10 dB SNR). We score the entities that matter for an order:
   brand present, pack number present, quantity present (as digits or number words).
2. **TTS latency.** Agent lines in Hindi, Tamil and English through the REST endpoint
   (total synthesis time and audio length). Streaming time-to-first-audio over the
   WebSocket is measured separately in the voice pipeline.

Honesty notes
-------------
* Synthetic speech is cleaner and more regular than real retailers; these numbers are an
  optimistic upper bound. Real-speech checks are a listed user action (native speakers).
* Noise is generated (pink + babble from another synthetic voice), not recorded shop noise.

Design decisions (kept next to the code by project rule)
--------------------------------------------------------
* Entity accuracy instead of WER: mixed-script transcripts make WER noisy, and what breaks
  an order is a wrong brand, pack or quantity. Alternative rejected: plain WER only.
* ``codemix`` mode: keeps brand words in Latin script, which the SKU resolver matches more
  reliably. Alternative kept as a fallback: ``transcribe`` (all-native script).

Usage
-----
    .venv/bin/python eval/spikes/sarvam_speech_spike.py
Writes eval/spikes/results/speech_sarvam.json and audio under outputs/spikes/speech/ (git-ignored).
"""

from __future__ import annotations

import base64
import io
import json
import re
import statistics
import subprocess
import time
import wave
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
AUDIO_DIR = ROOT / "outputs" / "spikes" / "speech"
RESULTS = Path(__file__).resolve().parent / "results" / "speech_sarvam.json"
KEY = dotenv_values(ROOT / ".env").get("SARVAM_API_KEY") or ""
HEADERS = {"api-subscription-key": KEY}

#: (id, language code, text for synthesis, expected brand tokens, expected pack token, expected qty)
UTTERANCES: list[tuple[str, str, str, list[str], str | None, int | None]] = [
    ("U01_basic", "hi-IN", "Parachute 500 ml के पंद्रह pieces भेज दीजिए।", ["parachute", "पैराशूट"], "500", 15),
    ("U02_two_items", "hi-IN", "Saffola Gold एक litre के दस packs भेज दो।", ["saffola", "सफोला", "सफ़ोला"], "1", 10),
    ("U03_self_repair", "hi-IN", "Parachute एक litre, दस... नहीं नहीं, बारह कर दो।", ["parachute", "पैराशूट"], "1", 12),
    ("U04_boxes", "hi-IN", "Saffola Active के दो box भेज दो।", ["saffola", "सफोला", "सफ़ोला"], None, 2),
    ("U05_darjan", "hi-IN", "Livon serum पचास ml वाला एक दर्जन चाहिए।", ["livon", "लिवॉन", "लिवोन"], "50", None),
    ("U06_saat", "hi-IN", "Set Wet gel के सात pieces भेजना।", ["set wet", "setwet", "सेट वेट"], None, 7),
    ("U07_nihar", "hi-IN", "Nihar का पाँच सौ ml वाला बीस भेज दो।", ["nihar", "निहार"], "500", 20),
    ("U08_pachaas", "hi-IN", "Parachute hair cream के पचास pieces।", ["parachute", "पैराशूट"], None, 50),
    ("U09_english", "en-IN", "Send me twenty pieces of Saffola Oats, five hundred gram.", ["saffola"], "500", 20),
    ("U10_fifteen_fifty", "en-IN", "Make it fifteen, not fifty.", [], None, 15),
    ("U11_tamil", "ta-IN", "Parachute 500 ml பத்து pieces வேணும்.", ["parachute", "பாராசூட்"], "500", 10),
    ("U12_callback", "hi-IN", "अभी busy हूँ, शाम पाँच बजे के बाद call करना।", [], None, 5),
]

#: Speakers for synthesis (all Bulbul v3 voices speak all 11 languages; different genders/timbres).
SYNTH_VOICES = ["shubh", "kavya", "ratan"]

#: Minimal number-word lexicon for scoring only (the production normaliser is far broader).
NUMBER_WORDS: dict[int, list[str]] = {
    2: ["two", "दो", "do"], 5: ["five", "पाँच", "पांच", "paanch"], 7: ["seven", "सात", "saat"],
    10: ["ten", "दस", "das", "பத்து"], 12: ["twelve", "बारह", "barah", "baarah", "दर्जन"],
    15: ["fifteen", "पंद्रह", "पन्द्रह", "pandrah"], 20: ["twenty", "बीस", "bees"],
    50: ["fifty", "पचास", "pachaas"],
}


def tts(text: str, lang: str, speaker: str) -> tuple[bytes, float]:
    """Synthesise one line with Bulbul v3 over REST.

    Args:
        text: Text in native script (Latin for brand words).
        lang: Sarvam language code, e.g. ``hi-IN``.
        speaker: Bulbul v3 speaker name.

    Returns:
        (WAV bytes at 24 kHz, request seconds).
    """
    body = {"text": text, "target_language_code": lang, "speaker": speaker, "model": "bulbul:v3", "pace": 1.0,
            "temperature": 0.6, "speech_sample_rate": 24000, "enable_preprocessing": True}
    t0 = time.perf_counter()
    r = httpx.post("https://api.sarvam.ai/text-to-speech", headers=HEADERS, json=body, timeout=60)
    dt = time.perf_counter() - t0
    r.raise_for_status()
    return base64.b64decode(r.json()["audios"][0]), dt


def wav_duration(wav_bytes: bytes) -> float:
    """Return the duration of a WAV byte string in seconds.

    Args:
        wav_bytes: A complete WAV file.

    Returns:
        Duration in seconds.
    """
    with wave.open(io.BytesIO(wav_bytes)) as w:
        return w.getnframes() / w.getframerate()


def resample(src: Path, dst: Path, rate: int) -> None:
    """Resample a WAV with ffmpeg (mono, 16-bit PCM).

    Args:
        src: Input WAV.
        dst: Output WAV.
        rate: Target sample rate in Hz.
    """
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-ac", "1", "-ar", str(rate), "-sample_fmt", "s16", str(dst)],
                   check=True)


def add_noise(src: Path, dst: Path, babble: Path, snr_db: float = 10.0, seed: int = 7) -> None:
    """Mix pink noise plus quiet babble into a WAV at a target signal-to-noise ratio.

    Args:
        src: Clean 8 kHz WAV.
        dst: Output path.
        babble: Another synthetic voice clip used as background chatter.
        snr_db: Target SNR in dB.
        seed: RNG seed (deterministic noise for reproducibility).
    """
    with wave.open(str(src)) as w:
        rate, x = w.getframerate(), np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float64)
    rng = np.random.default_rng(seed)
    white = rng.standard_normal(len(x))
    pink = np.cumsum(white)  # crude 1/f-ish noise, then high-passed by differencing the mean
    pink = pink - np.convolve(pink, np.ones(200) / 200, mode="same")
    with wave.open(str(babble)) as w:
        b = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float64)
    b = np.resize(b, len(x))
    noise = pink / (np.std(pink) + 1e-9) + 0.5 * b / (np.std(b) + 1e-9)
    p_sig, p_noise = np.mean(x ** 2), np.mean(noise ** 2)
    noise *= np.sqrt(p_sig / (p_noise * 10 ** (snr_db / 10)))
    y = np.clip(x + noise, -32768, 32767).astype(np.int16)
    with wave.open(str(dst), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(y.tobytes())


def stt(path: Path) -> tuple[dict[str, Any], float]:
    """Transcribe one WAV with saaras:v4 in codemix mode (language auto-detected).

    Args:
        path: WAV file.

    Returns:
        (response JSON, request seconds).
    """
    t0 = time.perf_counter()
    with path.open("rb") as fh:
        r = httpx.post("https://api.sarvam.ai/speech-to-text", headers=HEADERS, data={"model": "saaras:v4", "mode": "codemix"},
                       files={"file": (path.name, fh, "audio/wav")}, timeout=60)
    dt = time.perf_counter() - t0
    r.raise_for_status()
    return r.json(), dt


def entity_scores(transcript: str, brands: list[str], pack: str | None, qty: int | None) -> dict[str, bool | None]:
    """Score whether brand, pack and quantity survive transcription.

    Args:
        transcript: STT output.
        brands: Acceptable brand spellings (any one suffices); empty list = not scored.
        pack: Pack number that must appear (e.g. "500"); None = not scored.
        qty: Quantity that must appear as digits or a number word; None = not scored.

    Returns:
        Dict with ``brand``, ``pack``, ``qty`` booleans (None when not applicable).
    """
    t = transcript.lower()
    digits = set(re.findall(r"\d+", t))
    brand_ok = None if not brands else any(b.lower() in t for b in brands)
    pack_ok = None if pack is None else (pack in digits or (pack == "500" and any(w in t for w in ["five hundred", "पाँच सौ", "पांच सौ"]))
                                         or (pack == "1" and any(w in t for w in ["one", "एक", "1"])))
    qty_ok = None if qty is None else (str(qty) in digits or any(w in t for w in NUMBER_WORDS.get(qty, [])))
    return {"brand": brand_ok, "pack": pack_ok, "qty": qty_ok}


def main() -> None:
    """Run the TTS synthesis, the three STT conditions and write the JSON report."""
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    tts_lat: list[float] = []
    clips: list[tuple[str, str, Path]] = []
    for uid, lang, text, _, _, _ in UTTERANCES:
        for v in SYNTH_VOICES:
            p = AUDIO_DIR / f"{uid}_{v}_24k.wav"
            # Decision: reuse already-synthesised clips (saves TTS credit on reruns); TTS latency
            # is measured separately below on fresh agent lines, so caching does not bias it.
            if not p.exists():
                wav, _ = tts(text, lang, v)
                p.write_bytes(wav)
            clips.append((uid, v, p))
    for lang, line in [("hi-IN", "जी, Parachute Coconut Oil 1 litre के 4 pieces, ठीक है। और कुछ चाहिए?"),
                       ("hi-IN", "आपका order: Parachute Coconut Oil 1 litre के 4 pieces और Saffola Active 1 litre के 3 packs, कुल एक हज़ार सात सौ अस्सी रुपये। क्या मैं order place कर दूँ?"),
                       ("ta-IN", "சரி, Parachute 500 ml பத்து pieces சேர்த்துவிட்டேன். வேறு ஏதாவது வேண்டுமா?"),
                       ("en-IN", "Sure, I have updated Saffola Oats 500 gram to twenty pieces. Anything else today?")]:
        wav, dt = tts(line, lang, "priya")
        tts_lat.append(dt)
        (AUDIO_DIR / f"agent_{lang}_{len(tts_lat)}_priya.wav").write_bytes(wav)
        print(f"TTS {lang} {dt:.2f}s for {wav_duration(wav):.2f}s audio ({len(line)} chars)", flush=True)
    # Two background-chatter clips made up front, so no clip is ever mixed with itself.
    babble_a, babble_b = AUDIO_DIR / "babble_a_8k.wav", AUDIO_DIR / "babble_b_8k.wav"
    resample(clips[0][2], babble_a, 8000)
    resample(clips[3][2], babble_b, 8000)
    for uid, v, p in clips:
        spec = next(u for u in UTTERANCES if u[0] == uid)
        c16, c8, n8 = (AUDIO_DIR / f"{uid}_{v}_{s}.wav" for s in ("16k", "8k", "8k_noisy"))
        resample(p, c16, 16000)
        resample(p, c8, 8000)
        add_noise(c8, n8, babble_b if uid == clips[0][0] else babble_a)
        for cond, path in (("16k_clean", c16), ("8k_clean", c8), ("8k_noisy_10dB", n8)):
            res, dt = stt(path)
            sc = entity_scores(res.get("transcript", ""), spec[3], spec[4], spec[5])
            rows.append({"utt": uid, "voice": v, "cond": cond, "lang_expected": spec[1], "lang_detected": res.get("language_code"),
                         "lang_prob": res.get("language_probability"), "transcript": res.get("transcript"), "stt_s": round(dt, 3), **sc})
            print(f"{uid:<18} {v:<6} {cond:<14} {dt:.2f}s lang={res.get('language_code')} {sc} :: {res.get('transcript')}", flush=True)

    def rate(cond: str, field: str) -> str:
        """Return 'hits/applicable' for one entity field under one condition.

        Args:
            cond: Audio condition (``16k_clean``, ``8k_clean`` or ``8k_noisy_10dB``).
            field: Entity field of the scored rows (brand, pack or quantity).

        Returns:
            Hits over applicable rows, e.g. ``"21/21"``.
        """
        vals = [r[field] for r in rows if r["cond"] == cond and r[field] is not None]
        return f"{sum(vals)}/{len(vals)}"

    summary = {cond: {f: rate(cond, f) for f in ("brand", "pack", "qty")} |
               {"lang_match": f"{sum(r['lang_detected'] == r['lang_expected'] for r in rows if r['cond'] == cond)}/"
                              f"{sum(r['cond'] == cond for r in rows)}",
                "stt_p50_s": round(statistics.median([r['stt_s'] for r in rows if r['cond'] == cond]), 3)}
               for cond in ("16k_clean", "8k_clean", "8k_noisy_10dB")}
    report = {"run_at_local": time.strftime("%Y-%m-%d %H:%M:%S %Z"), "stt_model": "saaras:v4 (codemix, auto language)",
              "tts_model": "bulbul:v3", "synth_voices": SYNTH_VOICES, "summary": summary,
              "tts_rest_seconds": {"p50": round(statistics.median(tts_lat), 3), "max": round(max(tts_lat), 3), "n": len(tts_lat)},
              "rows": rows}
    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    RESULTS.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print("\nSUMMARY", json.dumps(summary, ensure_ascii=False, indent=1))
    print("TTS REST seconds", report["tts_rest_seconds"], "->", RESULTS)


if __name__ == "__main__":
    main()
