#!/usr/bin/env python3
"""End-to-end self-test of the hosted demo: a scripted "phone" and a scripted "Marico console" place a real call.

What it checks, in order (each step prints PASS/FAIL with timings):
1. the server is up (``/health``; Cloud Run reserves ``/healthz``) and the console sign-in works (when a
   passcode is required);
2. a phone joins as a retailer over ``/ws/device`` and the console feed (``/ws/console``) shows it online;
3. ``POST /api/live/call`` rings that phone; the ring arrives with a single-use token;
4. the phone answers on ``/ws/voice/{call_id}``: hello frame, then the agent's opening audio;
5. the phone speaks two retailer lines (synthesised with Sarvam TTS at 16 kHz and streamed in real time as 20 ms PCM16
   frames, then silence so the speech-to-text endpointing closes the turn); after each, the agent answers with audio
   and the console receives a ``call.turn`` event with the transcript and the cart;
6. barge-in (E33): the phone asks for the read-back and, while the agent is reading it, says a new request; the
   phone must receive ``{"type": "interrupt"}`` (the agent stops) and the console a turn with the request;
7. the phone hangs up; the console receives ``call.ended``.

A ring refused with a pre-call warning (409 ``precall_warning``: outside the shop's window, or a recent call on a
deployed database) is placed again with ``override``, as the console's "Call anyway" does, and reported.
The agent's audio is saved to ``<outputs>/voice/e2e_agent.wav`` for listening.

Usage::

    .venv/bin/python scripts/e2e_live_demo.py                       # starts a local server on a free port
    E2E_PASSCODE=... .venv/bin/python scripts/e2e_live_demo.py --base-url https://<service>.run.app   # deployed

It spends a little Sarvam (STT/TTS) and Gemini credit, like one short real call. Keys come from ``.env`` and are never
printed. Decision: drive the real HTTP and WebSocket APIs instead of calling Python functions, so the test covers what
the browser pages use (routing, auth cookie, ring token, audio framing) and can be pointed at the deployed service.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path
from typing import Any

import httpx
import websockets
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
FRAME_BYTES = 640  # 20 ms of PCM16 mono at 16 kHz
RETAILER_LINES = ["हाँ जी, बोलिए।", "Livon serum 100 ml ke 12 piece bhej dijiye."]
#: Asks for the read-back (a long agent line), then interrupts it with a new request (E33).
READBACK_LINE = "अब तक का ऑर्डर बता दीजिए।"
BARGE_IN_LINE = "रुको, Saffola Gold एक लीटर के पाँच भी जोड़ दो।"
#: Words that identify the barge-in request in the console's transcript (Latin or Devanagari spelling).
BARGE_IN_MARKERS = ("saffola", "सफोला", "सफ़ोला", "पाँच", "पांच", "5")
#: Longest acceptable time from the start of the barge-in speech to the agent's audio being stopped.
BARGE_IN_MAX_S = 5.0


def free_port() -> int:
    """Return a free local TCP port.

    Returns:
        The port number.
    """
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def synthesise_16k(text: str, key: str) -> bytes:
    """Synthesise a retailer line as raw PCM16 mono 16 kHz (Sarvam Bulbul v4 Flash, a different persona from the agent).

    Args:
        text: The line.
        key: Sarvam API key (never printed).

    Returns:
        Raw PCM bytes (WAV header removed).
    """
    body = {"text": text, "target_language_code": "hi-IN", "speaker": "aditya_hi_sales", "model": "bulbul:v4-flash",
            "speech_sample_rate": 16000, "pace": 1.0}
    r = httpx.post("https://api.sarvam.ai/text-to-speech", headers={"api-subscription-key": key}, json=body, timeout=30)
    r.raise_for_status()
    wav = base64.b64decode(r.json()["audios"][0])
    with wave.open(__import__("io").BytesIO(wav)) as w:
        assert w.getframerate() == 16000 and w.getnchannels() == 1 and w.getsampwidth() == 2
        return w.readframes(w.getnframes())


class Report:
    """Collects PASS/FAIL lines and timings for the final summary."""

    def __init__(self) -> None:
        """Start an empty report."""
        self.rows: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        """Record and print one check.

        Args:
            name: What was checked.
            ok: Whether it passed.
            detail: Measured values or the failure reason.

        Returns:
            ``ok``, so calls can be chained into conditions.
        """
        self.rows.append((name, ok, detail))
        print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}", flush=True)
        return ok


async def next_turn_with(console: Any, markers: tuple[str, ...], timeout: float) -> dict:
    """Read ``call.turn`` events until one's retailer transcript contains one of ``markers`` (case-insensitive).

    Args:
        console: The console feed socket.
        markers: Words that identify the wanted turn.
        timeout: Seconds before giving up.

    Returns:
        The matching event.

    Raises:
        TimeoutError: When no matching turn arrives in time.
    """
    deadline = time.monotonic() + timeout
    while True:
        turn = await next_json(console, "call.turn", max(0.1, deadline - time.monotonic()))
        heard = str((turn.get("user") or {}).get("text") or "").lower()
        if any(m.lower() in heard for m in markers):
            return turn


async def next_json(ws: Any, want: str, timeout: float, key: str = "type") -> dict:
    """Read text frames from a socket until one has ``key == want``; skip binary frames.

    Args:
        ws: An open websockets connection.
        want: The value to wait for.
        timeout: Seconds before giving up.
        key: Field to match (default ``type``).

    Returns:
        The matching message.

    Raises:
        TimeoutError: When no matching message arrives in time.
    """
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError(f"no {want!r} within {timeout} s")
        msg = await asyncio.wait_for(ws.recv(), left)
        if isinstance(msg, bytes):
            continue
        data = json.loads(msg)
        if data.get(key) == want:
            return data


class Phone:
    """The scripted retailer handset: receives agent audio, speaks lines in real time, tracks silence."""

    def __init__(self, ws: Any) -> None:
        """Wrap an open voice socket.

        Args:
            ws: The ``/ws/voice/{call_id}`` connection.
        """
        self.ws = ws
        self.audio = bytearray()
        self.last_audio_at = 0.0
        self.first_audio_at: float | None = None
        self.texts: list[dict] = []
        self.ended: dict | None = None
        self.chunk_times: list[float] = []  # arrival time of every agent audio chunk (for reply latency)
        self.interrupt_times: list[float] = []  # arrival time of every {"type": "interrupt"} (barge-in)

    async def pump(self) -> None:
        """Read everything the server sends until the socket closes (audio is kept for the WAV file)."""
        with contextlib.suppress(websockets.ConnectionClosed):
            async for msg in self.ws:
                if isinstance(msg, bytes):
                    now = time.monotonic()
                    self.chunk_times.append(now)
                    self.first_audio_at = self.first_audio_at or now
                    self.last_audio_at = now
                    self.audio.extend(msg)
                else:
                    data = json.loads(msg)
                    self.texts.append(data)
                    if data.get("type") == "interrupt":
                        self.interrupt_times.append(time.monotonic())
                    if data.get("type") == "end":
                        self.ended = data

    async def wait_quiet(self, quiet_s: float = 1.2, timeout: float = 40.0) -> None:
        """Wait until the agent has started and then stopped sending audio for ``quiet_s`` seconds.

        Args:
            quiet_s: Silence that counts as "the agent finished its line".
            timeout: Upper bound.
        """
        start = time.monotonic()
        while time.monotonic() - start < timeout:
            if self.last_audio_at and time.monotonic() - self.last_audio_at > quiet_s:
                return
            await asyncio.sleep(0.1)

    async def speak(self, pcm: bytes, silence_s: float = 1.6) -> float:
        """Stream PCM in real time as 20 ms frames, then silence for endpointing.

        Args:
            pcm: PCM16 mono 16 kHz audio.
            silence_s: Trailing silence.

        Returns:
            The monotonic time the speech (not the silence) ended.
        """
        for i in range(0, len(pcm), FRAME_BYTES):
            await self.ws.send(pcm[i:i + FRAME_BYTES].ljust(FRAME_BYTES, b"\0"))
            await asyncio.sleep(0.02)
        spoke_until = time.monotonic()
        for _ in range(int(silence_s / 0.02)):
            await self.ws.send(b"\0" * FRAME_BYTES)
            await asyncio.sleep(0.02)
        return spoke_until


async def run(base: str, passcode: str | None, sarvam_key: str, out_dir: Path) -> bool:
    """Run every step against ``base`` and print a summary.

    Args:
        base: Server base URL (http(s)://host[:port]).
        passcode: Console passcode, if the server requires one.
        sarvam_key: Key used to synthesise the retailer's lines.
        out_dir: Where the agent audio WAV is written.

    Returns:
        True when every check passed.
    """
    rep = Report()
    ws_base = base.replace("https://", "wss://").replace("http://", "ws://")
    lines = [synthesise_16k(t, sarvam_key) for t in RETAILER_LINES]
    readback_pcm, barge_pcm = synthesise_16k(READBACK_LINE, sarvam_key), synthesise_16k(BARGE_IN_LINE, sarvam_key)
    async with httpx.AsyncClient(base_url=base, timeout=20) as http:
        rep.check("health", (await http.get("/health")).status_code == 200)
        me = (await http.get("/api/auth/me")).json()
        headers: dict[str, str] = {}
        if me.get("auth_required"):
            r = await http.post("/api/auth/login", json={"passcode": passcode or ""})
            if not rep.check("console sign-in", r.status_code == 200, f"HTTP {r.status_code}"):
                return False
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in http.cookies.items())
        async with websockets.connect(f"{ws_base}/ws/console", additional_headers=headers) as console, \
                websockets.connect(f"{ws_base}/ws/device?retailer_id=R059&label=e2e") as device:
            hello = await next_json(console, "hello", 10)
            welcome = await next_json(device, "welcome", 10)
            rep.check("phone joined", bool(welcome.get("device_id")), f"device {welcome.get('device_id')}")
            joined = await next_json(console, "device.joined", 10)
            rep.check("console sees the phone", joined.get("device", {}).get("retailer_id") == "R059",
                      f"{len(hello.get('devices', []))} device(s) before")
            t_call = time.monotonic()
            body = {"device_id": welcome["device_id"], "voice": "sanchita"}
            r = await http.post("/api/live/call", json=body, headers=headers)
            note = ""
            if r.status_code == 409 and (r.json().get("detail") or {}).get("reason") == "precall_warning":
                warnings = [w["code"] for w in r.json()["detail"].get("warnings", [])]
                note = f" (after 'Call anyway': {', '.join(warnings)})"
                r = await http.post("/api/live/call", json={**body, "override": True}, headers=headers)
            if not rep.check("call placed", r.status_code == 200, f"HTTP {r.status_code} {r.text[:120]}{note}"):
                return False
            call_id = r.json()["call_id"]
            ring = await next_json(device, "ring", 10)
            rep.check("phone rang", ring.get("call_id") == call_id, f"{time.monotonic() - t_call:.2f} s after Call")
            t_answer = time.monotonic()
            async with websockets.connect(f"{ws_base}/ws/voice/{call_id}?token={ring['token']}", max_size=None) as vws:
                hello_v = json.loads(await asyncio.wait_for(vws.recv(), 10))
                rep.check("voice hello", hello_v.get("type") == "hello",
                          f"in {hello_v.get('in_rate')} Hz, out {hello_v.get('out_rate')} Hz, "
                          f"agent {hello_v.get('agent_name')}")
                phone = Phone(vws)
                pump = asyncio.create_task(phone.pump())
                await phone.wait_quiet()
                rep.check("opening audio", phone.first_audio_at is not None,
                          f"first audio {((phone.first_audio_at or t_answer) - t_answer):.2f} s after answer")
                for idx, pcm in enumerate(lines, 1):
                    before = len(phone.audio)
                    turn_task = asyncio.create_task(next_json(console, "call.turn", 45))
                    spoke_until = await phone.speak(pcm)
                    # Reply latency = first agent audio chunk after the retailer stopped speaking. It includes the
                    # server's end-of-turn silence, STT finalisation, the engine (and any LLM call), TTS first audio
                    # and the network: what the retailer hears as the pause.
                    first_reply = None
                    while time.monotonic() - spoke_until < 30:
                        later = [t for t in phone.chunk_times if t > spoke_until]
                        if len(phone.audio) > before and later:
                            first_reply = later[0]
                            break
                        await asyncio.sleep(0.05)
                    try:
                        turn = await turn_task
                    except TimeoutError:
                        turn = {}
                    user = (turn.get("user") or {}).get("text")
                    agent = (turn.get("agent") or {}).get("text")
                    cart = turn.get("cart", {}).get("lines", [])
                    rep.check(f"turn {idx}: transcript + reply", bool(user and agent),
                              f"heard {user!r} -> {str(agent)[:80]!r} | phase {turn.get('phase')} | "
                              f"cart {[(c['sku_id'], c['quantity']) for c in cart]}")
                    rep.check(f"turn {idx}: agent audio", first_reply is not None,
                              f"{(first_reply - spoke_until):.2f} s from end of speech to first reply audio"
                              if first_reply else "no audio")
                    await phone.wait_quiet()
                # Barge-in (E33): ask for the read-back, and while it plays, say a new request.
                spoke_until = await phone.speak(readback_pcm)
                while time.monotonic() - spoke_until < 30 and not [t for t in phone.chunk_times if t > spoke_until]:
                    await asyncio.sleep(0.05)
                await asyncio.sleep(0.8)  # the read-back is playing now
                interrupts_before = len(phone.interrupt_times)
                barge_turn = asyncio.create_task(next_turn_with(console, BARGE_IN_MARKERS, 45))
                barge_started = time.monotonic()
                await phone.speak(barge_pcm)
                while (len(phone.interrupt_times) == interrupts_before
                       and time.monotonic() - barge_started < BARGE_IN_MAX_S + 3):
                    await asyncio.sleep(0.05)
                stopped = phone.interrupt_times[interrupts_before:]
                rep.check("barge-in: agent stopped", bool(stopped) and stopped[0] - barge_started <= BARGE_IN_MAX_S,
                          f"{stopped[0] - barge_started:.2f} s after the retailer started speaking"
                          if stopped else "no interrupt message")
                try:
                    turn = await barge_turn
                    rep.check("barge-in: request heard", True,
                              f"heard {(turn.get('user') or {}).get('text')!r} -> "
                              f"{str((turn.get('agent') or {}).get('text'))[:80]!r} | cart "
                              f"{[(c['sku_id'], c['quantity']) for c in turn.get('cart', {}).get('lines', [])]}")
                except TimeoutError:
                    rep.check("barge-in: request heard", False, "no call.turn with the request")
                await phone.wait_quiet()
                ended_task = asyncio.create_task(next_json(console, "call.ended", 20))
                await vws.send(json.dumps({"type": "hangup"}))
                try:
                    ended = await ended_task
                    rep.check("call ended on console", True, f"outcome {ended.get('outcome')}, "
                              f"reason {ended.get('reason')}")
                except TimeoutError:
                    rep.check("call ended on console", False, "no call.ended")
                pump.cancel()
    out_dir.mkdir(parents=True, exist_ok=True)
    wav_path = out_dir / "e2e_agent.wav"
    with wave.open(str(wav_path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(int(hello_v.get("out_rate") or 24000))
        w.writeframes(bytes(phone.audio))
    print(f"\nagent audio -> {wav_path} ({len(phone.audio) / 2 / int(hello_v.get('out_rate') or 24000):.1f} s)")
    ok = all(r[1] for r in rep.rows)
    print(f"\n{'ALL PASSED' if ok else 'SOME CHECKS FAILED'}: {sum(r[1] for r in rep.rows)}/{len(rep.rows)}")
    return ok


def main() -> None:
    """Parse arguments, start a local server when no URL is given, run the test, stop the server."""
    ap = argparse.ArgumentParser(description="End-to-end test of the hosted demo (ring, voice, console feed)")
    ap.add_argument("--base-url", default=None, help="deployed service URL; default: start a local server")
    args = ap.parse_args()
    env = dotenv_values(ROOT / ".env")
    sarvam_key = env.get("SARVAM_API_KEY") or os.environ.get("SARVAM_API_KEY") or ""
    if not sarvam_key:
        sys.exit("SARVAM_API_KEY is needed (speech) and is not set in .env")
    if args.base_url:
        ok = asyncio.run(run(args.base_url.rstrip("/"), os.environ.get("E2E_PASSCODE"), sarvam_key,
                             ROOT / "outputs" / "voice"))
        sys.exit(0 if ok else 1)
    tmp = Path(tempfile.mkdtemp(prefix="e2e-"))
    port = free_port()
    passcode = "e2e-" + base64.urlsafe_b64encode(os.urandom(6)).decode()
    server_env = {**os.environ, "TELECALLER_DB_PATH": str(tmp / "e2e.db"), "TELECALLER_OUTPUTS": str(tmp / "out"),
                  "CONSOLE_PASSCODE": passcode, "PYTHONPATH": str(ROOT / "src")}
    log = open(tmp / "server.log", "w")  # noqa: SIM115 - closed in finally
    proc = subprocess.Popen([str(ROOT / ".venv" / "bin" / "python"), "-m", "uvicorn", "telecaller.web.main:app",
                             "--port", str(port), "--log-level", "warning"], cwd=ROOT, env=server_env,
                            stdout=log, stderr=subprocess.STDOUT)
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(120):
            with contextlib.suppress(httpx.HTTPError):
                if httpx.get(f"{base}/health", timeout=1).status_code == 200:
                    break
            time.sleep(0.5)
        ok = asyncio.run(run(base, passcode, sarvam_key, tmp / "out" / "voice"))
    finally:
        proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(10)
        log.close()
        print(f"server log: {tmp / 'server.log'}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
