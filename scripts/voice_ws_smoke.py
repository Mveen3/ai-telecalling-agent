"""Live smoke test of the hosted voice call: a scripted "phone" talks to ``run_voice_call`` over a real WebSocket.

What it does (one call, a few paise of Sarvam and Gemini usage; needs SARVAM_API_KEY, and the LLM keys for turns):
1. starts a local FastAPI app on a free port exposing ``run_voice_call`` at ``/ws/voice/{call_id}``;
2. connects a ``websockets`` client as the phone, checks the ``hello`` frame and measures the time to the agent's
   first audio;
3. streams 20 ms PCM16 16 kHz frames in real time like a microphone (silence between lines), speaking two
   retailer lines synthesised with Sarvam TTS REST ("हाँ जी, बोलिए।", then the Livon order line);
4. per line, measures end of speech -> first agent audio at the phone, and prints the server's ``call.turn``
   (transcript, reply, phase, cart, latency);
5. hangs up (as the phone, or as the console by cancelling the call task) and checks the ``end`` message and the
   ``call.ended`` event carry the matching reason.

Usage::

    .venv/bin/python scripts/voice_ws_smoke.py [--retailer R059] [--voice sanchita] [--hangup phone|console]
                                               [--db /tmp/smoke.db]

Decision: a scripted WebSocket phone over a browser test, because it needs no microphone or browser automation,
reproduces the exact wire protocol of ``ui/assets/retailer.js`` and gives repeatable timings. It never prints keys.
REQ: FR-02, FR-03 (and the voice latency targets in docs/design/ARCHITECTURE.md).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import FastAPI, WebSocket  # noqa: E402
from websockets.asyncio.client import connect  # noqa: E402

from telecaller.channels.voice_ws import run_voice_call  # noqa: E402
from telecaller.config import load_settings  # noqa: E402
from telecaller.data.repository import SQLiteRepository  # noqa: E402
from telecaller.dialogue.engine import DialogueEngine  # noqa: E402
from telecaller.providers.llm import build_chain  # noqa: E402
from telecaller.speech.gemini_tts import parse_wav  # noqa: E402

SARVAM_TTS_URL = "https://api.sarvam.ai/text-to-speech"
FRAME_BYTES = 640  # 20 ms of PCM16 mono at 16 kHz
LINES = ["हाँ जी, बोलिए।", "Livon serum 100 ml ke 12 piece bhej dijiye."]
AUDIO_GAP_S = 0.8  # no agent audio for this long = the agent finished its line


def free_port() -> int:
    """Ask the OS for a free TCP port on localhost.

    Returns:
        The port number.
    """
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def synthesise(text: str, key: str) -> bytes:
    """Synthesise one retailer line with Sarvam TTS REST at 16 kHz and strip the WAV container.

    Args:
        text: The line.
        key: ``SARVAM_API_KEY`` (sent as a header, never printed).

    Returns:
        Raw PCM16 mono 16 kHz samples.
    """
    body = {"text": text, "target_language_code": "hi-IN", "speaker": "aditya_hi_sales", "model": "bulbul:v4-flash",
            "speech_sample_rate": 16000}
    resp = httpx.post(SARVAM_TTS_URL, headers={"api-subscription-key": key}, json=body, timeout=30.0)
    resp.raise_for_status()
    pcm, rate, channels, bits = parse_wav(base64.b64decode(resp.json()["audios"][0]))
    if (rate, channels, bits) != (16000, 1, 16):
        raise RuntimeError(f"unexpected TTS format {rate} Hz x{channels} {bits}-bit")
    return pcm


class Phone:
    """The scripted phone: a real-time microphone stream plus a receiver that timestamps the agent's audio."""

    def __init__(self, ws: Any) -> None:
        """Wrap a connected client socket.

        Args:
            ws: The ``websockets`` client connection.
        """
        self.ws = ws
        self.speech: list[bytes] = []
        self.speech_done = asyncio.Event()
        self.messages: list[dict[str, Any]] = []
        self.audio_times: list[float] = []
        self.audio_bytes = 0
        self.ended = asyncio.Event()

    async def mic(self) -> None:
        """Send one 20 ms frame every 20 ms: queued speech first, silence otherwise (like a live microphone)."""
        silence = b"\x00" * FRAME_BYTES
        next_at = time.monotonic()
        while not self.ended.is_set():
            frame = self.speech.pop(0) if self.speech else silence
            if not self.speech and frame is not silence:
                self.speech_done.set()
            try:
                await self.ws.send(frame)
            except Exception:  # noqa: BLE001 - the server closed the call
                return
            next_at += 0.02
            await asyncio.sleep(max(0.0, next_at - time.monotonic()))

    async def receiver(self) -> None:
        """Record every server message: binary = agent audio (timestamped), text = JSON control message."""
        try:
            async for msg in self.ws:
                if isinstance(msg, bytes):
                    self.audio_times.append(time.monotonic())
                    self.audio_bytes += len(msg)
                else:
                    data = json.loads(msg)
                    data["_t"] = time.monotonic()
                    self.messages.append(data)
                    if data.get("type") == "end":
                        self.ended.set()
        except Exception:  # noqa: BLE001 - connection closed
            pass
        self.ended.set()

    async def say(self, pcm: bytes) -> float:
        """Queue a line and wait until its last frame has been sent.

        Args:
            pcm: PCM16 16 kHz samples.

        Returns:
            Monotonic time the last speech frame was sent.
        """
        self.speech_done.clear()
        self.speech.extend(pcm[i:i + FRAME_BYTES].ljust(FRAME_BYTES, b"\x00") for i in range(0, len(pcm), FRAME_BYTES))
        await self.speech_done.wait()
        return time.monotonic()

    async def wait_audio_after(self, t: float, timeout: float) -> float | None:
        """Wait for the first agent audio frame received after ``t``.

        Args:
            t: Monotonic reference time.
            timeout: Seconds to wait.

        Returns:
            The arrival time, or None on timeout.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            first = next((x for x in self.audio_times if x > t), None)
            if first is not None:
                return first
            await asyncio.sleep(0.02)
        return None

    async def wait_quiet(self, timeout: float) -> None:
        """Wait until no agent audio has arrived for ``AUDIO_GAP_S`` (the agent finished speaking).

        Args:
            timeout: Seconds to wait at most.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            last = self.audio_times[-1] if self.audio_times else 0.0
            if time.monotonic() - last >= AUDIO_GAP_S:
                return
            await asyncio.sleep(0.05)


async def wait_for(events: list[dict[str, Any]], kind: str, count: int, timeout: float) -> dict[str, Any] | None:
    """Wait until ``count`` events of ``kind`` were published; return the last one.

    Args:
        events: The collected events.
        kind: Event type.
        count: How many must exist.
        timeout: Seconds to wait.

    Returns:
        The ``count``-th event, or None on timeout.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = [e for e in events if e.get("type") == kind]
        if len(found) >= count:
            return found[count - 1]
        await asyncio.sleep(0.05)
    return None


def show_turn(event: dict[str, Any] | None) -> None:
    """Print a turn event's transcript, reply, phase, cart and latency.

    Args:
        event: The ``call.turn`` event (None = missing).
    """
    if event is None:
        print("  call.turn: MISSING")
        return
    cart = [(ln["sku_id"], ln["name"], ln["quantity"]) for ln in event["cart"]["lines"]]
    print(f"  heard   : {(event.get('user') or {}).get('text')!r} ({(event.get('user') or {}).get('language')})")
    print(f"  reply   : {(event.get('agent') or {}).get('text')!r}")
    print(f"  phase   : {event['phase']}  language: {event['language']}  moves: {event['moves']}")
    print(f"  cart    : {cart}  total_inr: {event['cart']['total_inr']}")
    print(f"  latency : {event.get('latency')}")


async def main() -> int:
    """Run the smoke call and print the measurements.

    Returns:
        Process exit code (0 = every check passed).
    """
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--retailer", default="R059")
    ap.add_argument("--voice", default="sanchita")
    ap.add_argument("--hangup", choices=["phone", "console"], default="phone",
                    help="who ends the call: the phone ({'type': 'hangup'}) or the console (task cancellation)")
    ap.add_argument("--db", default=str(Path(tempfile.mkdtemp(prefix="voice-smoke-")) / "smoke.db"))
    args = ap.parse_args()
    settings = load_settings()  # also loads .env into the environment (names only are ever printed)
    key = os.environ.get("SARVAM_API_KEY", "")
    print(f"keys: SARVAM_API_KEY={'set' if key else 'MISSING'} GEMINI_API_KEY="
          f"{'set' if os.environ.get('GEMINI_API_KEY') else 'missing'}")
    if not key:
        return 2
    lines = [synthesise(text, key) for text in LINES]
    print("retailer lines:", [f"{len(p) / 32000:.2f} s" for p in lines])

    repo = SQLiteRepository(Path(args.db), settings.paths.resolve(settings.paths.workbook))
    engine = DialogueEngine(repo, settings, build_chain(settings.llm))
    events: list[dict[str, Any]] = []
    result: dict[str, Any] = {}
    running: dict[str, asyncio.Task[dict[str, Any]]] = {}

    async def on_event(event: dict[str, Any]) -> None:
        """Collect and print one console event (interim captions are only counted).

        Args:
            event: The event.
        """
        event = {**event, "_t": time.monotonic()}
        events.append(event)
        if event["type"] == "call.caption" and not event.get("final"):
            return
        detail = event.get("text") if event["type"] == "call.caption" else event.get("speaking", event.get("phase"))
        print(f"    [event] {event['type']:<20} {event.get('speaker', '')} {str(detail)[:90]}")

    app = FastAPI()

    @app.websocket("/ws/voice/{call_id}")
    async def voice(websocket: WebSocket, call_id: str) -> None:
        """Accept the phone and run the call (as the web backend does).

        Args:
            websocket: The socket.
            call_id: Call id from the path.
        """
        await websocket.accept()
        task = asyncio.create_task(run_voice_call(websocket, engine=engine, settings=settings,
                                                  retailer_id=args.retailer, call_id=call_id, voice=args.voice,
                                                  on_event=on_event, max_seconds=120))
        running["call"] = task
        try:
            result.update(await task)
        except asyncio.CancelledError:
            result["cancelled"] = task.cancelled()  # the console hang-up path re-raises after ending gracefully

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    serve = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    ok = True
    t0 = time.monotonic()
    async with connect(f"ws://127.0.0.1:{port}/ws/voice/call-smoke-{int(time.time())}", max_size=None) as ws:
        hello = json.loads(await ws.recv())
        print(f"hello: {hello}")
        ok &= hello.get("type") == "hello" and hello.get("in_rate") == 16000
        phone = Phone(ws)
        tasks = [asyncio.create_task(phone.receiver()), asyncio.create_task(phone.mic())]
        first = await phone.wait_audio_after(t0, 20.0)
        print(f"time to first agent audio: {first - t0:.2f} s" if first else "NO AGENT AUDIO")
        ok &= first is not None
        await phone.wait_quiet(30.0)
        print(f"opening finished after {time.monotonic() - t0:.1f} s")
        for i, pcm in enumerate(lines, start=1):
            print(f"\nretailer line {i}: {LINES[i - 1]!r}")
            turns_before = sum(e["type"] == "call.turn" for e in events)
            spoken = await phone.say(pcm)
            reply_audio = await phone.wait_audio_after(spoken, 20.0)
            turn = await wait_for(events, "call.turn", turns_before + 1, 10.0)
            print(f"  end of speech -> first agent audio at the phone: "
                  f"{reply_audio - spoken:.2f} s" if reply_audio else "  NO REPLY AUDIO")
            await phone.wait_quiet(30.0)
            new_turns = [e for e in events if e["type"] == "call.turn"][turns_before:]
            print(f"  engine turns for this line: {len(new_turns)}")
            for event in new_turns or [None]:
                show_turn(event)
            ok &= reply_audio is not None and turn is not None
        if args.hangup == "console":
            running["call"].cancel()  # what the web backend does on POST /api/live/hangup/{call_id}
        else:
            await ws.send(json.dumps({"type": "hangup"}))
        try:
            await asyncio.wait_for(phone.ended.wait(), 6.0)
        except TimeoutError:
            pass
        end_msgs = [m for m in phone.messages if m.get("type") == "end"]
        print(f"\nend message: {end_msgs[-1] if end_msgs else 'MISSING'}")
        for t in tasks:
            t.cancel()
    ended = await wait_for(events, "call.ended", 1, 8.0)
    print(f"call.ended: reason={ended and ended.get('reason')} summary={ended and ended.get('summary')}")
    print(f"runner result: {result}")
    types = {m.get("type") for m in phone.messages}
    print(f"phone message types: {sorted(types)}; agent audio received: {phone.audio_bytes / 48000:.1f} s")
    expected = "console_hung_up" if args.hangup == "console" else "retailer_hung_up"
    ok &= bool(end_msgs) and end_msgs[-1].get("reason") == expected
    ok &= ended is not None and ended.get("reason") == expected
    server.should_exit = True
    await serve
    repo.close()
    print("\nSMOKE", "PASSED" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
