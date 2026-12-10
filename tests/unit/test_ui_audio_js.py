"""The retailer phone's audio (``ui/assets/audio.js``), run in Node with stubbed browser audio APIs.

Covered: the microphone is released when the retailer hangs up while the browser's permission prompt is still open
(``MicCapture.stop()`` during a pending ``start()``), and the normal start/stop path still opens and then releases it;
talk-over ducking: the agent's volume drops within ~0.2 s when the retailer talks over it, never for echo, clicks or
the retailer's own turn, comes back by itself after a backchannel or steady noise, and the server's interrupt stops
everything at once.
The tests are skipped when Node is not installed (the Python suite must stay runnable everywhere).
REQ: FC-01 (two-way voice on the phone), DL-A (hosted prototype), E33 (barge-in), E34 (backchannels); privacy: the
microphone is never left open.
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
#: The Node harness for talk-over ducking (synthetic microphone levels; a stubbed AudioContext for the player).
TALKOVER_HARNESS = Path(__file__).parent / "js" / "talkover_harness.mjs"
#: Longest acceptable time from the retailer's first speech frame to the duck decision (the goal is a perceived stop
#: within ~0.3 s; the 40 ms ramp and the device's audio latency come on top).
DUCK_DECISION_MAX_MS = 200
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


def run_talkover(scenario: str) -> dict[str, Any]:
    """Run one talk-over scenario in Node and return its JSON report.

    Args:
        scenario: A scenario name from the harness (e.g. ``"speech-ducks-fast"``).

    Returns:
        The scenario's measurements.
    """
    assert NODE is not None
    done = subprocess.run([NODE, str(TALKOVER_HARNESS), AUDIO_JS.as_uri(), scenario], capture_output=True, text=True,
                          timeout=30, check=True)
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_D26_mic_released_when_retailer_hangs_up_during_permission_prompt() -> None:
    """``stop()`` while ``getUserMedia`` is pending: the late stream is stopped and ``start()`` rejects (AbortError).

    Otherwise the phone would keep recording after its call ended, and ``retailer.js`` would open the voice socket
    for a call it shows as ended.
    """
    report = run_harness("stop-during-start")
    assert report == {"start": "rejected (AbortError)", "trackStopped": True, "streamHeld": False,
                      "liveAfterStart": False}


def test_D26_mic_normal_start_then_stop_releases_the_microphone() -> None:
    """The normal path is unchanged: ``start()`` resolves with a live track, ``stop()`` then releases it."""
    report = run_harness("normal")
    assert report == {"start": "resolved", "trackStopped": True, "streamHeld": True, "liveAfterStart": True}


@pytest.mark.parametrize("scenario", ["speech-ducks-fast", "quiet-speaker-ducks", "speech-over-strong-echo-ducks"])
def test_E33_phone_ducks_the_agent_within_200_ms_of_talk_over(scenario: str) -> None:
    """The retailer talking over the agent lowers its volume after 160-200 ms of speech, before the server knows a word.

    Covers a normal voice, a quiet one (RMS 0.025-0.035) and a loud one over a loudspeaker's strong echo.
    """
    latency = run_talkover(scenario)["duckLatencyMs"]
    assert latency is not None and latency <= DUCK_DECISION_MAX_MS


@pytest.mark.parametrize("scenario", ["echo-never-ducks", "blip-no-duck", "not-playing-no-duck"])
def test_E33_phone_never_ducks_for_echo_clicks_or_the_retailers_own_turn(scenario: str) -> None:
    """Echo, a click or cough, and the retailer's own turn never lower the agent's volume.

    The echo case leaks up to 60% of the agent's playback back into the microphone, 100 ms late.
    """
    report = run_talkover(scenario)
    assert report.get("ducks", report.get("events")) == 0


def test_E34_backchannel_duck_comes_back_without_a_server_interrupt() -> None:
    """A "haan" (400 ms) ducks the agent, and with no interrupt from the server the volume returns 1.2 s later."""
    report = run_talkover("backchannel-restores")
    assert report["actions"] == ["duck", "restore"]
    assert report["duckLatencyMs"] <= DUCK_DECISION_MAX_MS and report["restoreAfterDuckMs"] == 1200


def test_E34_steady_noise_ducks_once_and_never_pumps() -> None:
    """Steady loud noise ducks the agent once, comes back after 3 s and never pumps.

    No new duck while the noise lasts; after a quiet moment, the retailer's speech ducks the agent again.
    """
    report = run_talkover("steady-noise-bounded")
    assert report["actions"] == ["duck", "restore", "duck", "restore"]
    assert report["forcedRestoreAfterMs"] == 3000 and report["secondDuckAtMs"] >= 7000


def test_E33_server_interrupt_stops_ducked_playback_at_once() -> None:
    """The real PcmPlayer ducks to 0.18 with a 40 ms ramp; the server's interrupt then stops it all at once.

    Every scheduled source is stopped and the volume is reset to full, so the next reply starts at normal volume.
    """
    report = run_talkover("player-duck-then-interrupt")
    assert report["framesToDuck"] is not None and report["framesToDuck"] <= 10
    assert report["duckedGain"] == pytest.approx(0.18) and report["rampS"] == pytest.approx(0.04, abs=0.001)
    assert report["allStopped"] and not report["speaking"]
    assert report["gainAfterInterrupt"] == 1 and not report["duckedAfterInterrupt"]


def test_E33_line_end_and_mute_leave_no_duck() -> None:
    """A duck still on when the agent's line ends is dropped, and a muted retailer never ducks the agent."""
    ended = run_talkover("player-line-end-restores")
    assert ended == {"duckedBefore": True, "duckedAfter": False, "gainAfter": 1}
    assert run_talkover("player-muted-no-duck") == {"ducked": False, "gain": 1}


def test_D26_player_releases_the_mic_listener_on_close() -> None:
    """Closing the player removes its microphone listener; a player built without a microphone has no detector."""
    assert run_talkover("player-close-unsubscribes") == {"listenersBefore": 1, "listenersAfter": 0,
                                                         "plainHasDetector": False}
