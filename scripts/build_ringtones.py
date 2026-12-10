"""Synthesise the two call sounds used by the web UI into ``src/telecaller/ui/assets/sounds/``.

- ``ringtone.wav``: the retailer phone's incoming-call ringtone, a bright marimba-style melody (3.2 s loop).
- ``ringback.wav``: the Marico console's ringback while the phone rings, a soft two-note chime (3.0 s loop).

What this script owns: the note patterns, the instrument model (a few decaying partials per note) and the WAV
encoding. What it must never do: download or copy third-party audio; both sounds are generated here from simple
maths, so they are original, royalty-free and reproducible byte for byte.

Run from the repository root: ``python scripts/build_ringtones.py`` (standard library only).

Decision: synthesised sounds over a downloaded "royalty-free" ringtone, because there is no licence to verify or
attribute, the files are small and the script documents exactly what plays.
Decision: notes between about 880 Hz and 1.8 kHz with bright overtones for the phone, over the previous 400/450 Hz
WebAudio double ring, because small phone speakers reproduce little below ~500 Hz (the old ring was nearly silent
on phones) and a marimba-like timbre is pleasant at full volume.
Decision: 16-bit mono WAV at 22.05 kHz over MP3/OGG, because every mobile browser plays PCM WAV and the encoder
needs nothing outside the standard library; each file is ~130-140 KB and is cached by the browser.
REQ: D26 (hosted ring flow), E45 (a call that rings must be noticed).
"""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "src" / "telecaller" / "ui" / "assets" / "sounds"
#: Sample rate (Hz): enough for overtones up to ~10 kHz, half the size of 44.1 kHz.
RATE = 22050
#: Attack time of every note (s): fast enough to sound struck, slow enough to avoid a click.
ATTACK_S = 0.004
#: Fade-out at the end of each loop (s), so the loop point is exactly silent and never clicks.
FADE_S = 0.25

#: Marimba-like bar: (frequency ratio, relative amplitude, decay time constant in s). Real marimba bars have
#: their second mode near 4x and third near 10x the fundamental; short decays on the overtones give the "wood".
MARIMBA = [(1.0, 1.0, 0.42), (3.93, 0.32, 0.09), (9.54, 0.09, 0.035)]
#: Soft bell for the ringback: fundamental plus a weak octave and twelfth, longer decay, no sharp overtones.
BELL = [(1.0, 1.0, 0.65), (2.0, 0.22, 0.30), (3.0, 0.08, 0.18)]

#: Phone ringtone: (start time s, MIDI note). An original rising A-major arpeggio phrase, answered once.
RINGTONE_NOTES = [
    (0.00, 81), (0.12, 85), (0.24, 88), (0.36, 93), (0.60, 88), (0.72, 93),
    (1.20, 81), (1.32, 85), (1.44, 88), (1.56, 92), (1.80, 90), (1.92, 88),
]
RINGTONE_LOOP_S = 3.2
#: Console ringback: a gentle "ring-ring" of two soft chimes (G5 then B5), then silence.
RINGBACK_NOTES = [(0.00, 79), (0.10, 83), (0.55, 79), (0.65, 83)]
RINGBACK_LOOP_S = 3.0


def midi_hz(note: int) -> float:
    """Frequency of a MIDI note number (A4 = 69 = 440 Hz).

    Args:
        note: MIDI note number.

    Returns:
        Frequency in Hz.
    """
    return 440.0 * 2 ** ((note - 69) / 12)


def render(notes: list[tuple[float, int]], loop_s: float, partials: list[tuple[float, float, float]],
           peak: float) -> list[float]:
    """Render a note pattern into one loop of samples, normalised to ``peak``.

    Each note is a sum of exponentially decaying sine partials with a short half-cosine attack; partials above
    90% of the Nyquist frequency are skipped (no aliasing). The last ``FADE_S`` seconds fade to exact silence, so
    the loop point never clicks.

    Args:
        notes: (start time in s, MIDI note) pairs.
        loop_s: Loop length in seconds.
        partials: (frequency ratio, amplitude, decay s) triples (the instrument).
        peak: Target peak level in (0, 1].

    Returns:
        Float samples in [-peak, peak].
    """
    n = int(round(loop_s * RATE))
    buf = [0.0] * n
    nyquist = RATE / 2
    attack = int(ATTACK_S * RATE)
    for start, note in notes:
        f0 = midi_hz(note)
        i0 = int(round(start * RATE))
        for ratio, amp, tau in partials:
            f = f0 * ratio
            if f > 0.9 * nyquist:
                continue
            length = min(n - i0, int(tau * 8 * RATE))  # 8 time constants: below -69 dB
            w = 2 * math.pi * f / RATE
            for k in range(length):
                env = math.exp(-k / (tau * RATE))
                if k < attack:
                    env *= 0.5 - 0.5 * math.cos(math.pi * k / attack)
                buf[i0 + k] += amp * env * math.sin(w * k)
    fade = int(FADE_S * RATE)
    for k in range(fade):
        buf[n - fade + k] *= 0.5 + 0.5 * math.cos(math.pi * k / fade)
    buf[-1] = 0.0
    top = max(abs(x) for x in buf) or 1.0
    return [peak * x / top for x in buf]


def write_wav(path: Path, samples: list[float]) -> None:
    """Write mono 16-bit PCM WAV.

    Args:
        path: Output file.
        samples: Float samples in [-1, 1].
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = b"".join(struct.pack("<h", max(-32767, min(32767, int(round(x * 32767))))) for x in samples)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(frames)


def build(out_dir: Path = OUT_DIR) -> dict[str, Path]:
    """Render both sounds into ``out_dir``.

    Args:
        out_dir: Target folder.

    Returns:
        Sound name -> written path.
    """
    out = {
        "ringtone": out_dir / "ringtone.wav",
        "ringback": out_dir / "ringback.wav",
    }
    # The phone rings loud and bright (it may be on a shop counter); the console ringback is quieter.
    write_wav(out["ringtone"], render(RINGTONE_NOTES, RINGTONE_LOOP_S, MARIMBA, peak=0.89))
    write_wav(out["ringback"], render(RINGBACK_NOTES, RINGBACK_LOOP_S, BELL, peak=0.5))
    return out


def main() -> None:
    """Build the sounds and print their sizes."""
    for name, path in build().items():
        print(f"{name}: {path.relative_to(ROOT)} ({path.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
