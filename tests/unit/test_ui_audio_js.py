"""The retailer phone's microphone capture (``ui/assets/audio.js``), run in Node with stubbed browser audio APIs.

Covered: the microphone is released when the retailer hangs up while the browser's permission prompt is still open
(``MicCapture.stop()`` during a pending ``start()``), and the normal start/stop path still opens and then releases it.
The tests are skipped when Node is not installed (the Python suite must stay runnable everywhere).
REQ: FC-01 (two-way voice on the phone), DL-A (hosted prototype); privacy: the microphone is never left open.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from telecaller.config import ROOT

#: The module under test.
AUDIO_JS = ROOT / "src" / "telecaller" / "ui" / "assets" / "audio.js"
#: The Node harness that stubs getUserMedia, AudioWorkletNode and the audio nodes.
HARNESS = Path(__file__).parent / "js" / "mic_capture_harness.mjs"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js is not installed")


def run_harness(scenario: str) -> dict[str, Any]:
    """Run one MicCapture scenario in Node and return its JSON report.

    Args:
        scenario: ``"stop-during-start"`` or ``"normal"`` (see the harness header).

    Returns:
        ``{"start", "trackStopped", "streamHeld", "liveAfterStart"}``.
    """
    assert NODE is not None
    done = subprocess.run([NODE, str(HARNESS), AUDIO_JS.as_uri(), scenario], capture_output=True, text=True,
                          timeout=30, check=True)
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_mic_released_when_retailer_hangs_up_during_permission_prompt() -> None:
    """``stop()`` while ``getUserMedia`` is pending: the late stream is stopped and ``start()`` rejects (AbortError).

    Before the fix the start resolved, the track stayed live and the stream was kept, so the phone kept recording
    after its call had ended, and ``retailer.js`` went on to open the voice socket for a call it showed as ended.
    """
    report = run_harness("stop-during-start")
    assert report == {"start": "rejected (AbortError)", "trackStopped": True, "streamHeld": False,
                      "liveAfterStart": False}


def test_mic_normal_start_then_stop_releases_the_microphone() -> None:
    """The normal path is unchanged: ``start()`` resolves with a live track, ``stop()`` then releases it."""
    report = run_harness("normal")
    assert report == {"start": "resolved", "trackStopped": True, "streamHeld": True, "liveAfterStart": True}
