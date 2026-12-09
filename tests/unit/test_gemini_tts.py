"""Offline tests of the Gemini TTS service used for Assamese: request shape, audio decoding and the HTTP path.

No network: the HTTP request goes through ``httpx.MockTransport``. REQ: FR-03, E36.
"""

from __future__ import annotations

import asyncio
import base64
import json
import struct

import httpx
import pytest
from pipecat.transcriptions.language import Language

from telecaller.speech.gemini_tts import (
    GeminiHTTPError,
    GeminiTTSService,
    build_tts_request,
    decode_tts_audio,
    extract_inline_audio,
    gemini_language_code,
    parse_wav,
    split_for_tts,
)


def _wav(pcm: bytes, *, rate: int = 24000, channels: int = 1, bits: int = 16, extra_chunk: bool = False,
         data_size: int | None = None) -> bytes:
    """Build a RIFF/WAVE payload around PCM samples.

    Args:
        pcm: Sample bytes.
        rate: Sample rate.
        channels: Channel count.
        bits: Bits per sample.
        extra_chunk: Insert a ``LIST`` chunk (odd length, padded) before ``data``.
        data_size: Override the data chunk size (0 mimics streaming encoders).

    Returns:
        The WAV bytes.
    """
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * channels * bits // 8, channels * bits // 8, bits)
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt
    if extra_chunk:
        body += b"LIST" + struct.pack("<I", 3) + b"abc\x00"
    body += b"data" + struct.pack("<I", len(pcm) if data_size is None else data_size) + pcm
    return b"RIFF" + struct.pack("<I", len(body)) + body


def test_E36_language_codes_for_gemini() -> None:
    """Assamese stays as-IN; Sarvam's Odia od-IN becomes or-IN; Pipecat enums and bare codes are accepted."""
    assert gemini_language_code("as-IN") == "as-IN"
    assert gemini_language_code(None) == "as-IN"
    assert gemini_language_code("od-IN") == "or-IN" and gemini_language_code("or") == "or-IN"
    assert gemini_language_code(Language.AS_IN) == "as-IN"
    assert gemini_language_code("hi_in") == "hi-IN" and gemini_language_code("as") == "as-IN"


def test_D25_request_asks_for_audio_only_with_voice_and_language() -> None:
    """The body asks for AUDIO, the preset's prebuilt voice and the call language, and carries the exact text."""
    body = build_tts_request("নমস্কাৰ", language="as-IN", voice="Kore")
    assert body["contents"][0]["parts"][0]["text"] == "নমস্কাৰ"
    cfg = body["generationConfig"]
    assert cfg["responseModalities"] == ["AUDIO"]
    assert cfg["speechConfig"]["languageCode"] == "as-IN"
    assert cfg["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Kore"


def test_D25_split_for_tts_merges_short_sentences() -> None:
    """Sentence chunks keep order, short fragments merge, blank text gives no chunks."""
    text = "নমস্কাৰ। মই Marico ৰ পৰা AI সহায়ক কৈছোঁ। আপুনি দুই মিনিট কথা পাতিব পাৰিবনে?"
    chunks = split_for_tts(text, min_chars=20)
    assert " ".join(chunks).split() == text.split()
    assert all(len(c) >= 20 for c in chunks[:-1])
    assert split_for_tts("   ") == []
    assert split_for_tts("Short. Tiny.", min_chars=40) == ["Short. Tiny."]


def test_D25_extract_inline_audio_and_errors() -> None:
    """Audio is read from the first part with inlineData; blocked or audio-less answers raise a clear error."""
    audio = b"\x01\x02\x03\x04"
    resp = {"candidates": [{"content": {"parts": [{"text": "x"}, {"inlineData": {
        "mimeType": "audio/L16;codec=pcm;rate=24000", "data": base64.b64encode(audio).decode()}}]}}]}
    assert extract_inline_audio(resp) == ("audio/L16;codec=pcm;rate=24000", audio)
    with pytest.raises(ValueError, match="blockReason=SAFETY"):
        extract_inline_audio({"promptFeedback": {"blockReason": "SAFETY"}})
    with pytest.raises(ValueError, match="no audio"):
        extract_inline_audio({"candidates": [{"content": {"parts": [{"text": "x"}]}, "finishReason": "OTHER"}]})


def test_D25_parse_wav_walks_chunks_and_handles_streaming_sizes() -> None:
    """Extra chunks before ``data`` are skipped and a 0 data size means "to the end" (streaming encoders)."""
    pcm = b"\x00\x01" * 100
    assert parse_wav(_wav(pcm, extra_chunk=True)) == (pcm, 24000, 1, 16)
    assert parse_wav(_wav(pcm, data_size=0))[0] == pcm
    assert parse_wav(_wav(pcm + b"\x07"))[0] == pcm  # trailing half sample dropped
    with pytest.raises(ValueError):
        parse_wav(b"not a wav file at all")


def test_D25_decode_wav_pcm_and_stereo_downmix() -> None:
    """WAV and raw L16 both decode to mono PCM16 with the right rate; stereo is averaged; bad formats raise."""
    mono = struct.pack("<4h", 100, -100, 200, -200)
    assert decode_tts_audio("audio/wav", _wav(mono)) == (mono, 24000)
    assert decode_tts_audio("audio/L16;codec=pcm;rate=16000", mono) == (mono, 16000)
    assert decode_tts_audio("audio/pcm", mono + b"\x01") == (mono, 24000)  # default rate, half sample dropped
    stereo = struct.pack("<4h", 100, 300, -100, -300)
    assert decode_tts_audio("audio/L16;rate=24000;channels=2", stereo) == (struct.pack("<2h", 200, -200), 24000)
    with pytest.raises(ValueError, match="unsupported audio format"):
        decode_tts_audio("audio/mpeg", b"\xff\xfb")
    with pytest.raises(ValueError, match="sample width"):
        decode_tts_audio("audio/wav", _wav(b"\x00" * 6, bits=24))


def test_D25_service_requires_api_key() -> None:
    """A missing key fails when the pipeline is built, never in the middle of a call."""
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        GeminiTTSService(api_key="", model="gemini-tts")


def test_D25_synthesise_sends_key_in_header_and_decodes_audio() -> None:
    """One request per chunk: key only in the header, model in the URL, audio decoded; HTTP errors keep status."""
    pcm = struct.pack("<3h", 1, 2, 3)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Answer like Gemini: WAV audio for the TTS model, 429 for any other model.

        Args:
            request: The outgoing request.

        Returns:
            The mocked response.
        """
        seen.append(request)
        if "gemini-tts-test" not in request.url.path:
            return httpx.Response(429, json={"error": {"message": "quota exceeded"}})
        data = base64.b64encode(_wav(pcm)).decode()
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [
            {"inlineData": {"mimeType": "audio/wav", "data": data}}]}}]})

    async def scenario() -> None:
        """Run a good and a failing request against the mock transport."""
        svc = GeminiTTSService(api_key="test-key", model="gemini-tts-test", voice="Puck", language="as-IN")
        svc._client = httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                        headers={"x-goog-api-key": "test-key"})
        assert await svc._synthesise("নমস্কাৰ") == (pcm, 24000)
        svc._settings.model = "other-model"
        with pytest.raises(GeminiHTTPError) as err:
            await svc._synthesise("নমস্কাৰ")
        assert err.value.status == 429 and "quota" in err.value.message
        await svc._close_client()

    asyncio.run(scenario())
    first = seen[0]
    assert first.headers["x-goog-api-key"] == "test-key" and "key=" not in str(first.url)
    assert first.url.path.endswith("/models/gemini-tts-test:generateContent")
    sent = json.loads(first.content)
    assert sent["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Puck"
