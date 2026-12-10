"""The incoming-call ringtone (retailer phone) and the ringback tone (Marico console).

Both sounds are synthesised by ``scripts/build_ringtones.py`` (original tones, no third-party audio) and served
from ``ui/assets/sounds/``. These tests check the committed files are what the script builds, and that they are
the kind of sound a phone speaker can actually play: mono 16-bit PCM, a short seamless loop, no clipping, and
most of the energy well above the ~300-500 Hz band that small phone speakers barely reproduce (the old
400/450 Hz tone was nearly inaudible on phones).
REQ: FC-01 (the retailer's phone rings audibly when Marico calls), DL-A (hosted prototype).
"""

from __future__ import annotations

import importlib.util
import wave
from pathlib import Path
from types import ModuleType

import numpy as np
import pytest

from telecaller.config import ROOT

#: Where the served sounds live.
SOUNDS = ROOT / "src" / "telecaller" / "ui" / "assets" / "sounds"
#: The generator script.
BUILDER = ROOT / "scripts" / "build_ringtones.py"


def _builder() -> ModuleType:
    """Import ``scripts/build_ringtones.py`` as a module (``scripts`` is not a package).

    Returns:
        The loaded module.
    """
    spec = importlib.util.spec_from_file_location("build_ringtones", BUILDER)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _read(path: Path) -> tuple[wave._wave_params, np.ndarray]:
    """Read a WAV file.

    Args:
        path: The file.

    Returns:
        (wave params, samples as float in [-1, 1]).
    """
    with wave.open(str(path), "rb") as w:
        params = w.getparams()
        frames = w.readframes(params.nframes)
    return params, np.frombuffer(frames, dtype="<i2").astype(np.float64) / 32768.0


@pytest.mark.parametrize("name", ["ringtone", "ringback"])
def test_FC01_ring_sounds_are_short_clean_mono_loops(name: str) -> None:
    """Each sound is mono 16-bit PCM, 2-5 s long, never clips, and fades to near silence at the loop seam."""
    params, x = _read(SOUNDS / f"{name}.wav")
    assert (params.nchannels, params.sampwidth) == (1, 2)
    duration = params.nframes / params.framerate
    assert 2.0 <= duration <= 5.0
    assert np.max(np.abs(x)) < 0.95, "peak must leave headroom (no clipping on phone speakers)"
    # The loop restarts with no click: the last 10 ms are near silence.
    tail = x[-int(params.framerate * 0.01) :]
    assert np.max(np.abs(tail)) < 0.02


@pytest.mark.parametrize("name", ["ringtone", "ringback"])
def test_FC01_ring_sounds_sit_where_phone_speakers_are_loud(name: str) -> None:
    """At least 80% of the spectral energy is above 700 Hz, where small phone speakers are efficient."""
    params, x = _read(SOUNDS / f"{name}.wav")
    power = np.abs(np.fft.rfft(x)) ** 2
    freqs = np.fft.rfftfreq(len(x), d=1.0 / params.framerate)
    assert power[freqs >= 700].sum() / power.sum() >= 0.8


def test_FC01_phone_ringtone_is_louder_than_console_ringback() -> None:
    """The retailer's phone rings louder than the console's quiet ringback (a shop is a noisy place)."""
    _, ring = _read(SOUNDS / "ringtone.wav")
    _, back = _read(SOUNDS / "ringback.wav")
    assert np.max(np.abs(ring)) > np.max(np.abs(back))


def test_FC01_committed_sounds_match_the_generator(tmp_path: Path) -> None:
    """Rebuilding the sounds gives byte-identical files, so the served audio is reproducible from source."""
    built = _builder().build(tmp_path)
    for name, path in built.items():
        assert path.read_bytes() == (SOUNDS / f"{name}.wav").read_bytes(), name
