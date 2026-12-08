"""LLM clients: Sarvam (primary), Gemini (fallback), a scripted stand-in for tests, and the fallback chain.

Decisions:
* D04: ``sarvam-105b-conversations`` is the primary (23/25 tool cases, p50 0.32 s in our spike).
* D05: one retry, then ``gemini-3.1-flash-lite``, then None (the engine speaks a scripted safe reply and
  offers a callback). A failed model never produces an invented answer.
* Thin httpx clients over the vendors' SDKs: explicit timeouts, no hidden retries, one code path for the
  OpenAI-compatible Sarvam API and Gemini's REST API, and token counts for the cost log.
Keys come from ``.env`` (SARVAM_API_KEY, GEMINI_API_KEY) and are never logged.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from telecaller.config import LLMSettings, ModelRef


@dataclass
class LLMResult:
    """One model response.

    Attributes:
        text: Reply text (may be empty when only tools were called).
        tool_calls: ``[{"name": ..., "arguments": {...}}]``.
        provider: Which provider answered.
        latency_s: Wall-clock latency.
        usage: Token counts when the provider reports them.
    """

    text: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    provider: str = ""
    latency_s: float = 0.0
    usage: dict[str, int] = field(default_factory=dict)


class LLMClient(Protocol):
    """A chat model with tool calling."""

    def chat(self, system: str, messages: list[dict[str, str]], tools: list[dict[str, Any]]) -> LLMResult:
        """Send one chat request."""


class SarvamLLM:
    """Sarvam's OpenAI-compatible chat completions (``sarvam-105b-conversations``, reasoning off)."""

    URL = "https://api.sarvam.ai/v1/chat/completions"

    def __init__(self, ref: ModelRef, max_tokens: int = 300, temperature: float = 0.2) -> None:
        """Configure the client.

        Args:
            ref: Model and timeout.
            max_tokens: Output cap (short turns: about 25 words).
            temperature: Low, for consistent phrasing.
        """
        self.ref, self.max_tokens, self.temperature = ref, max_tokens, temperature
        # Decision: one persistent client per provider (keep-alive), because a fresh TLS handshake per turn
        # added seconds to the first reply in live tests; the warm connection keeps turns near 0.3-0.5 s.
        self._client = httpx.Client(timeout=httpx.Timeout(ref.timeout_s, connect=3.0))

    def chat(self, system: str, messages: list[dict[str, str]], tools: list[dict[str, Any]]) -> LLMResult:
        """Call the API once (no retries here; the chain retries).

        Args:
            system: System prompt.
            messages: Chat history.
            tools: OpenAI-style function tools.

        Returns:
            The parsed result.

        Raises:
            httpx.HTTPError: On timeout or HTTP error.
        """
        body: dict[str, Any] = {"model": self.ref.model, "messages": [{"role": "system", "content": system}, *messages],
                                "max_tokens": self.max_tokens, "temperature": self.temperature}
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
        t0 = time.perf_counter()
        r = self._client.post(self.URL, json=body,
                              headers={"api-subscription-key": os.environ.get("SARVAM_API_KEY", "")})
        r.raise_for_status()
        data = r.json()
        msg = data["choices"][0]["message"]
        calls = []
        for tc in msg.get("tool_calls") or []:
            args = tc["function"].get("arguments") or "{}"
            parsed = json.loads(args) if isinstance(args, str) else args
            calls.append({"name": tc["function"]["name"], "arguments": parsed})
        return LLMResult(text=(msg.get("content") or "").strip(), tool_calls=calls, provider=self.ref.model,
                         latency_s=time.perf_counter() - t0, usage=data.get("usage") or {})


class GeminiLLM:
    """Gemini REST ``generateContent`` with function declarations (fallback; synthetic data only on free tier)."""

    def __init__(self, ref: ModelRef, max_tokens: int = 300, temperature: float = 0.2) -> None:
        """Configure the client.

        Args:
            ref: Model and timeout.
            max_tokens: Output cap.
            temperature: Sampling temperature.
        """
        self.ref, self.max_tokens, self.temperature = ref, max_tokens, temperature
        self._client = httpx.Client(timeout=httpx.Timeout(ref.timeout_s, connect=3.0))

    def chat(self, system: str, messages: list[dict[str, str]], tools: list[dict[str, Any]]) -> LLMResult:
        """Call the API once.

        Args:
            system: System prompt.
            messages: Chat history (roles user/assistant).
            tools: Function declarations.

        Returns:
            The parsed result.

        Raises:
            httpx.HTTPError: On timeout or HTTP error.
        """
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.ref.model}:generateContent"
        contents = [{"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
                    for m in messages]
        config = {"maxOutputTokens": self.max_tokens, "temperature": self.temperature}
        body: dict[str, Any] = {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents,
                                "generationConfig": config}
        if tools:
            body["tools"] = [{"functionDeclarations": tools}]
        t0 = time.perf_counter()
        r = self._client.post(url, json=body, headers={"x-goog-api-key": os.environ.get("GEMINI_API_KEY", "")})
        r.raise_for_status()
        data = r.json()
        parts = (data.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
        text = " ".join(p["text"] for p in parts if "text" in p).strip()
        calls = [{"name": p["functionCall"]["name"], "arguments": p["functionCall"].get("args", {})}
                 for p in parts if "functionCall" in p]
        return LLMResult(text=text, tool_calls=calls, provider=self.ref.model, latency_s=time.perf_counter() - t0,
                         usage=data.get("usageMetadata") or {})


class ScriptedLLM:
    """Offline stand-in: returns queued results in order (scenario tests), or a fixed default."""

    def __init__(self, results: list[LLMResult] | None = None, default: LLMResult | None = None) -> None:
        """Queue results.

        Args:
            results: Results to return in order.
            default: Returned when the queue is empty (None means "no answer").
        """
        self.results = list(results or [])
        self.default = default
        self.calls: list[dict[str, Any]] = []

    def chat(self, system: str, messages: list[dict[str, str]], tools: list[dict[str, Any]]) -> LLMResult:
        """Return the next queued result and record the request.

        Args:
            system: System prompt.
            messages: Chat history.
            tools: Tools offered.

        Returns:
            The next result.

        Raises:
            TimeoutError: When nothing is queued and there is no default (simulates an outage).
        """
        self.calls.append({"system": system, "messages": messages, "tools": [t["name"] for t in tools]})
        if self.results:
            return self.results.pop(0)
        if self.default is not None:
            return self.default
        raise TimeoutError("scripted LLM has no answer")


class LLMChain:
    """Primary with retries, then fallback; returns None when every provider fails (D05)."""

    def __init__(self, primary: LLMClient, fallback: LLMClient | None = None, retries: int = 1) -> None:
        """Build the chain.

        Args:
            primary: First provider.
            fallback: Second provider.
            retries: Extra attempts on the primary.
        """
        self.primary, self.fallback, self.retries = primary, fallback, retries
        self.failures: list[str] = []

    def chat(self, system: str, messages: list[dict[str, str]], tools: list[dict[str, Any]]) -> LLMResult | None:
        """Try the primary (with retries), then the fallback.

        Args:
            system: System prompt.
            messages: Chat history.
            tools: Tools offered.

        Returns:
            The first successful result, or None.
        """
        for attempt in range(1 + self.retries):
            try:
                return self.primary.chat(system, messages, tools)
            except Exception as exc:  # noqa: BLE001 - any provider failure moves down the chain
                self.failures.append(f"primary attempt {attempt + 1}: {type(exc).__name__}")
        if self.fallback is not None:
            try:
                return self.fallback.chat(system, messages, tools)
            except Exception as exc:  # noqa: BLE001
                self.failures.append(f"fallback: {type(exc).__name__}")
        return None


def build_chain(s: LLMSettings) -> LLMChain:
    """The production chain from settings (Sarvam, then Gemini).

    Args:
        s: LLM settings.

    Returns:
        The chain.
    """
    primary = SarvamLLM(s.primary, s.max_tokens, s.temperature)
    fallback = GeminiLLM(s.fallback, s.max_tokens, s.temperature) if s.fallback else None
    return LLMChain(primary, fallback, s.retries)
