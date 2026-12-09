"""LLM clients for the dialogue engine and the offline judge, the hedged fallback chain, and provider-error helpers.

What this module owns
---------------------
* ``GeminiLLM``: Gemini ``generateContent`` over two backends that share one request body: the Gemini API
  ("AI Studio", header ``x-goog-api-key`` with ``GEMINI_API_KEY``, used on a laptop) and Vertex AI (an OAuth access
  token of the Cloud Run service account, so production needs no API key). Also ``generate_json`` for the judge.
* ``SarvamLLM``: Sarvam's OpenAI-compatible chat completions (``sarvam-105b-conversations``), the hedged fallback.
* ``GoogleAccessTokenProvider``: thread-safe, cached access tokens for Vertex AI (metadata server first, then
  Application Default Credentials).
* ``LLMChain``: the primary, then the fallback. With ``hedge_after_s`` set, the fallback starts in parallel when the
  primary is still silent after that many seconds (a hedged request) and the first usable answer wins. When every
  provider fails the chain returns None and the engine speaks its scripted safe reply and offers a callback.
* ``build_chain`` / ``build_judge`` / ``chain_plan``: clients from settings, with credential checks and no network
  call (start-up and tests must never touch the network).
* ``ProviderErrorInfo`` / ``error_info`` / ``call_with_retries``: read Google and Sarvam error bodies (HTTP status,
  reason, RetryInfo delay, quota metrics such as the free tier) for the offline tools (judge, spike, preflight).
* ``ScriptedLLM``: an offline stand-in for tests.

What it must never do
---------------------
* Print, log or store a key or an access token (only key *names* and error reasons appear in logs).
* Sleep or retry inside a live turn beyond the configured ``retries``: a live turn gets an answer within its time
  budget or falls back. ``call_with_retries`` exists for offline tools only.
* Make a network call while building a chain.
* Hold business logic: prompts, tools and rails live in ``telecaller.dialogue``.

Decisions (details next to the code):
* D24 (ADR 0018, the user's decision of 2026-12-09): Gemini is the primary for every LLM use; Sarvam is the hedged
  fallback; STT and TTS stay on Sarvam.
* Thin httpx clients instead of the vendors' SDKs: explicit timeouts, no hidden retries, one persistent keep-alive
  connection per client, the same JSON body on both Gemini backends, and token counts for the cost log.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, TypeVar

import httpx

from telecaller.config import LLMSettings, ModelRef

log = logging.getLogger(__name__)

T = TypeVar("T")

# ----------------------------------------------------------------------------------------------------------- constants
#: Gemini API ("AI Studio") REST base. The key travels in the ``x-goog-api-key`` header, never in the URL, so URLs
#: that appear in error messages and logs carry no secret.
AI_STUDIO_BASE = "https://generativelanguage.googleapis.com/v1beta"

#: Vertex AI REST version. Decision: the stable ``v1`` surface over ``v1beta1`` (the google-genai SDK's default),
#: because the request uses only long-standing fields (contents, tools, generationConfig with thinkingConfig and
#: responseSchema). Revisit if Vertex answers HTTP 400 "unknown field" for a field here.
VERTEX_API_VERSION = "v1"

#: Vertex multi-region locations. They are served from ``aiplatform.{loc}.rep.googleapis.com`` and not from the
#: ``{loc}-aiplatform`` host pattern of single regions (google-genai 3.8.0 ``_api_client.py`` builds the same hosts).
VERTEX_MULTI_REGIONS = frozenset({"us", "eu"})

#: OAuth scope for Vertex AI calls.
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"

#: GCE / Cloud Run metadata server: access token of the instance's service account (no key file in the container).
METADATA_TOKEN_URL = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
#: Seconds before the metadata server is asked again after a failure that ADC could not cover either.
METADATA_RETRY_S = 30.0

#: Extra output tokens reserved for thoughts, per thinking level, added on top of the reply budget.
#: Why: Google's thinking guides (Gemini API and Vertex AI, read 2026-12-09) state that ``maxOutputTokens`` covers
#: thinking tokens *and* the reply, and that a model that hits the limit while thinking returns a truncated or empty
#: reply (thinking tokens are billed either way). We saw exactly this failure with another vendor: sarvam-105b with
#: reasoning "low" spent 399 of a 400-token cap on reasoning and returned empty replies in most cases
#: (eval/spikes/results/llm_sarvam-105b-low.json, 8/25 passed).
#: The numbers are headroom, not a target: billing counts the tokens actually generated, so a higher cap costs
#: nothing unless the model really thinks that long. ``minimal`` produced no thought tokens at all in the spike
#: (no ``thoughtsTokenCount`` in eval/spikes/results/llm_gemini-3.6-flash.json), so it gets no allowance. Each level
#: roughly quadruples ``low`` (1k), matching the documented "more reasoning per level" ladder; unknown levels get the
#: ``high`` allowance because an empty reply is worse than a larger cap.
THINKING_ALLOWANCE: dict[str, int] = {"minimal": 0, "low": 1024, "medium": 4096, "high": 8192, "xhigh": 16384}

#: Finish reasons that mean the reply must not be used (blocked or malformed); the chain then falls back.
BLOCKED_FINISH_REASONS = frozenset({"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "RECITATION",
                                    "IMAGE_SAFETY", "MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL"})

#: HTTP statuses worth retrying in offline tools: quota/rate (429), overload (503) and transient server errors (500,
#: 504), the codes Google's Gemini API troubleshooting guide marks as temporary.
RETRYABLE_STATUS = frozenset({429, 500, 503, 504})

#: Margin added to the slowest leg of a hedged request to get the chain's hard deadline (seconds). It covers a cold
#: TLS handshake and a first Vertex token fetch on top of the per-request read timeouts.
DEADLINE_MARGIN_S = 1.0

#: Worker threads for hedged requests (module-level so every chain and every concurrent call shares them).
#: Decision: a thread pool over asyncio here, because the engine's ``handle`` is synchronous (the voice channel runs
#: it in a worker thread) and sync httpx requests block; 16 threads cover 3 concurrent calls x 2 legs plus losing
#: requests that are still finishing in the background.
_HEDGE_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="llm-hedge")

_GEMINI_MAJOR = re.compile(r"^gemini-(\d+)")
_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)s\s*$")
_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


# ------------------------------------------------------------------------------------------------------------- results
@dataclass
class LLMResult:
    """One model response, as the dialogue engine consumes it.

    Attributes:
        text: Reply text (may be empty when only tools were called).
        tool_calls: ``[{"name": ..., "arguments": {...}}]``.
        provider: Model id that answered.
        latency_s: Seconds the caller waited. A raw client reports its own request time; ``LLMChain`` replaces it with
            the wall-clock time of the whole chain call (hedge delay and failed attempts included), because that is
            the silence the retailer hears.
        usage: Integer token counts reported by the provider.
        hedged: True when the chain had both providers in flight (the primary was still silent at the hedge delay).
        route: How the chain got this answer, e.g. ``"primary"`` or ``"fallback (hedged)"`` (empty from a raw client).
        provider_latency_s: The answering provider's own request time (set by the chain).
    """

    text: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    provider: str = ""
    latency_s: float = 0.0
    usage: dict[str, int] = field(default_factory=dict)
    hedged: bool = False
    route: str = ""
    provider_latency_s: float | None = None


@dataclass
class JSONResult:
    """A structured (JSON-mode) Gemini response, used by the offline judge.

    Attributes:
        data: The parsed JSON value.
        text: The raw JSON text as returned.
        provider: Model id that answered.
        latency_s: Request time in seconds.
        usage: Integer token counts.
    """

    data: Any
    text: str
    provider: str
    latency_s: float
    usage: dict[str, int] = field(default_factory=dict)


class LLMClient(Protocol):
    """A chat model with tool calling (the interface the chain and the engine depend on)."""

    def chat(self, system: str, messages: list[dict[str, str]], tools: list[dict[str, Any]]) -> LLMResult:
        """Send one chat request.

        Args:
            system: System prompt.
            messages: Chat history, roles ``user``/``assistant``.
            tools: Neutral tool declarations (``name``, ``description``, ``parameters``).

        Returns:
            The parsed result.
        """


class GeminiResponseError(RuntimeError):
    """Gemini answered HTTP 200 but the reply is unusable (blocked prompt, blocked or truncated reply, bad JSON)."""


class LLMTruncatedError(RuntimeError):
    """A reply was cut at the output-token limit; a cut sentence is never spoken, so the chain falls back."""


# ------------------------------------------------------------------------------------------------------ error helpers
@dataclass(frozen=True)
class ProviderErrorInfo:
    """What a provider error means, read from the HTTP status and the error body (never contains a secret).

    Attributes:
        status_code: HTTP status, or None when no response arrived (timeout, connection error).
        status: Provider status word, e.g. ``RESOURCE_EXHAUSTED`` (Google) or an error code (Sarvam).
        reason: One-line, shortened error message.
        retry_after_s: Delay the server asked for (Google ``RetryInfo`` or a ``Retry-After`` header), if any.
        quota_metrics: Quota metrics named in a Google ``QuotaFailure`` (e.g. ``..._free_tier_requests``).
        quota_ids: Quota ids named in a Google ``QuotaFailure`` (e.g. ``...PerDayPerProjectPerModel-FreeTier``).
        transport: True when the failure happened below HTTP (timeout, DNS, connection reset).
    """

    status_code: int | None
    status: str = ""
    reason: str = ""
    retry_after_s: float | None = None
    quota_metrics: tuple[str, ...] = ()
    quota_ids: tuple[str, ...] = ()
    transport: bool = False

    @property
    def free_tier(self) -> bool:
        """True when the quota that failed belongs to the Gemini API free tier (billing is not linked)."""
        return any("free_tier" in m.lower() for m in self.quota_metrics) or any(
            "freetier" in q.lower().replace("_", "").replace("-", "") for q in self.quota_ids)

    @property
    def daily_quota(self) -> bool:
        """True when a per-day quota is exhausted, so retrying within minutes cannot succeed."""
        return any("perday" in q.lower() for q in self.quota_ids)

    @property
    def retryable(self) -> bool:
        """True for transient failures: transport errors and HTTP 429/500/503/504."""
        return self.transport or self.status_code in RETRYABLE_STATUS

    def describe(self) -> str:
        """One line for logs and reports, e.g. ``HTTP 429 RESOURCE_EXHAUSTED: You exceeded your current quota``.

        Returns:
            The description.
        """
        head = f"HTTP {self.status_code}" if self.status_code is not None else "no HTTP response"
        if self.status:
            head += f" {self.status}"
        return f"{head}: {self.reason}" if self.reason else head


class RateLimitedError(RuntimeError):
    """An offline tool should stop calling this model for now (daily quota, or the server asks to wait too long).

    Attributes:
        info: The parsed provider error.
        why: Plain-language reason.
    """

    def __init__(self, info: ProviderErrorInfo, why: str) -> None:
        """Build the error.

        Args:
            info: The parsed provider error.
            why: Plain-language reason, e.g. "daily quota exhausted".
        """
        super().__init__(f"rate-limited: {why} ({info.describe()})")
        self.info = info
        self.why = why


def _redact(text: str) -> str:
    """Remove any configured key value from a text (defence in depth: provider errors do not echo keys today).

    Args:
        text: Text that may be logged or printed.

    Returns:
        The text with key values replaced by ``[redacted]``.
    """
    for name in ("GEMINI_API_KEY", "SARVAM_API_KEY"):
        value = os.environ.get(name) or ""
        if len(value) >= 8 and value in text:
            text = text.replace(value, "[redacted]")
    return text


def _short(text: str, limit: int = 240) -> str:
    """Collapse whitespace, redact keys and shorten a message to one line.

    Args:
        text: Any message.
        limit: Maximum length.

    Returns:
        The shortened single-line text.
    """
    one = " ".join(_redact(str(text)).split())
    return one if len(one) <= limit else one[: limit - 3] + "..."


def _parse_duration(value: Any) -> float | None:
    """Read a protobuf Duration as Google sends it in JSON (``"41s"``, ``"41.6s"``) or as ``{"seconds": 41}``.

    Args:
        value: The raw ``retryDelay`` value.

    Returns:
        Seconds, or None when absent or unreadable.
    """
    if isinstance(value, str):
        m = _DURATION.match(value)
        return float(m.group(1)) if m else None
    if isinstance(value, dict) and ("seconds" in value or "nanos" in value):
        try:
            return float(value.get("seconds", 0)) + float(value.get("nanos", 0)) / 1e9
        except (TypeError, ValueError):
            return None
    return None


def _parse_retry_after(value: str | None) -> float | None:
    """Read a numeric ``Retry-After`` header (HTTP-date forms are ignored).

    Args:
        value: Header value.

    Returns:
        Seconds, or None.
    """
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None


def response_error_info(resp: httpx.Response) -> ProviderErrorInfo:
    """Parse an HTTP error response from Google (Gemini API, Vertex AI) or Sarvam.

    Google's error body is ``{"error": {"code", "message", "status", "details": [RetryInfo, QuotaFailure, ...]}}``;
    Sarvam uses ``{"error": {"message", "code"}}``; anything else falls back to the raw text (shortened).

    Args:
        resp: The error response.

    Returns:
        The parsed information.
    """
    try:
        body = resp.json()
    except ValueError:
        body = None
    status, reason = "", ""
    retry: float | None = None
    metrics: list[str] = []
    ids: list[str] = []
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        if isinstance(err.get("status"), str):
            status = err["status"]
        elif isinstance(err.get("code"), str):
            status = err["code"]
        reason = str(err.get("message") or "")
        for detail in err.get("details") or []:
            if not isinstance(detail, dict):
                continue
            kind = str(detail.get("@type", ""))
            if kind.endswith("RetryInfo"):
                retry = _parse_duration(detail.get("retryDelay"))
            elif kind.endswith("QuotaFailure"):
                for v in detail.get("violations") or []:
                    if isinstance(v, dict):
                        metrics.append(str(v.get("quotaMetric") or ""))
                        ids.append(str(v.get("quotaId") or ""))
    elif isinstance(body, dict):
        reason = str(body.get("message") or body.get("detail") or "")
    if not reason:
        reason = resp.text
    if retry is None:
        retry = _parse_retry_after(resp.headers.get("retry-after"))
    return ProviderErrorInfo(resp.status_code, status, _short(reason), retry,
                             tuple(m for m in metrics if m), tuple(i for i in ids if i))


def error_info(exc: BaseException) -> ProviderErrorInfo:
    """Describe any provider failure: HTTP errors (with the body parsed), transport errors, or other exceptions.

    Args:
        exc: The exception raised by a client.

    Returns:
        The parsed information (never contains a secret).
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return response_error_info(exc.response)
    if isinstance(exc, httpx.TransportError):
        return ProviderErrorInfo(None, type(exc).__name__, _short(str(exc)) or type(exc).__name__, transport=True)
    return ProviderErrorInfo(None, type(exc).__name__, _short(str(exc)))


def call_with_retries(fn: Callable[[], T], *, max_attempts: int = 3, max_delay_s: float = 60.0,
                      default_delay_s: float = 2.0, sleep: Callable[[float], None] = time.sleep,
                      on_retry: Callable[[int, float, ProviderErrorInfo], None] | None = None) -> T:
    """Run ``fn`` with polite retries on transient provider errors. For OFFLINE tools only (judge, spike, preflight).

    Rules: retry HTTP 429/500/503/504 and transport errors; wait the server's ``RetryInfo``/``Retry-After`` delay,
    else ``default_delay_s`` doubled per attempt; give up at once with ``RateLimitedError`` when a per-day quota is
    exhausted or the server asks to wait longer than ``max_delay_s`` (so a run stops cleanly instead of failing every
    remaining case); re-raise any other error, and the last error after ``max_attempts``.

    Decision: never used by the live chain, because a retailer on the line cannot wait for a back-off; live turns
    rely on the hedged fallback instead.

    Args:
        fn: Zero-argument callable making one request.
        max_attempts: Total attempts including the first (>= 1).
        max_delay_s: Longest server-requested delay we honour.
        default_delay_s: First back-off when the server gives no delay.
        sleep: Sleep function (injectable for tests).
        on_retry: Called as ``on_retry(attempt, delay_s, info)`` before each wait.

    Returns:
        ``fn()``'s result.

    Raises:
        RateLimitedError: Daily quota exhausted or the requested delay is too long.
        httpx.HTTPError: A non-retryable error, or the last error after all attempts.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except (httpx.HTTPStatusError, httpx.TransportError) as exc:
            info = error_info(exc)
            if not info.retryable:
                raise
            if info.daily_quota:
                raise RateLimitedError(info, "daily quota exhausted; retrying today will not help") from exc
            delay = info.retry_after_s if info.retry_after_s is not None else default_delay_s * 2 ** (attempt - 1)
            if delay > max_delay_s:
                why = f"the server asks to wait {delay:.0f} s (limit {max_delay_s:.0f} s)"
                raise RateLimitedError(info, why) from exc
            if attempt >= max_attempts:
                raise
            if on_retry is not None:
                on_retry(attempt, delay, info)
            sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover - the loop always returns or raises


# ------------------------------------------------------------------------------------------- Gemini request helpers
def thinking_allowance(level: str | None) -> int:
    """Extra ``maxOutputTokens`` to reserve for thoughts at a thinking level (see ``THINKING_ALLOWANCE``).

    Args:
        level: ``minimal`` | ``low`` | ``medium`` | ``high`` | ``xhigh`` (any case) or None.

    Returns:
        Tokens to add to the reply budget (0 for None and ``minimal``).
    """
    if not level:
        return 0
    return THINKING_ALLOWANCE.get(level.lower(), THINKING_ALLOWANCE["high"])


def sampling_params_supported(model: str) -> bool:
    """Whether a Gemini model still honours ``temperature`` (Gemini 2.x and older do; Gemini 3 and later do not).

    Decision: omit ``temperature`` for Gemini 3+ models. Google's Gemini 3.6 guide (read 2026-12-09) says
    "temperature, top_p, and top_k are deprecated and ignored ... Remove these parameters from all requests", and the
    tool-calling spike measured every Gemini model without a temperature, so production sends what was measured.
    Sarvam still receives the configured temperature.

    Args:
        model: Gemini model id.

    Returns:
        True when the request may carry ``temperature``.
    """
    m = _GEMINI_MAJOR.match(model)
    return not (m and int(m.group(1)) >= 3)


def canonical_schema(node: Any) -> Any:
    """Return a copy of an OpenAPI-style schema with ``type`` values in upper case (``object`` -> ``OBJECT``).

    Decision: send the proto enum spelling that the official google-genai SDK sends to both backends, instead of the
    lower-case spelling, because the Gemini API accepts both (measured, and the SDK's own traffic) while the Vertex
    path cannot be tested before deployment; the canonical form is the lower-risk choice for Vertex. Property *names*
    are never changed (a property called ``type`` stays ``type``).

    Args:
        node: A schema (dict), a list, or a scalar.

    Returns:
        The canonical copy.
    """
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k == "type" and isinstance(v, str):
                out[k] = v.upper()
            elif k == "properties" and isinstance(v, dict):
                out[k] = {name: canonical_schema(sub) for name, sub in v.items()}
            else:
                out[k] = canonical_schema(v)
        return out
    if isinstance(node, list):
        return [canonical_schema(x) for x in node]
    return node


def gemini_contents(messages: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Convert chat messages to Gemini ``contents``.

    Roles ``assistant``/``model`` become ``model``, everything else ``user``. Empty messages are dropped (Gemini
    rejects empty text parts) and consecutive messages of one role are merged into one content with several parts,
    so the request always alternates roles. A history may start with a model turn (the agent's opening line); the
    Gemini API accepts that (spike case CS01 passed with such a history on 2026-12-08).

    Args:
        messages: ``[{"role": ..., "content": ...}]``.

    Returns:
        The ``contents`` list.

    Raises:
        ValueError: When no message has text (Gemini needs at least one content).
    """
    contents: list[dict[str, Any]] = []
    for m in messages:
        text = str(m.get("content") or "").strip()
        if not text:
            continue
        role = "model" if m.get("role") in ("assistant", "model") else "user"
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].append({"text": text})
        else:
            contents.append({"role": role, "parts": [{"text": text}]})
    if not contents:
        raise ValueError("Gemini needs at least one non-empty message")
    return contents


def gemini_endpoint(model: str, *, backend: str, project: str | None = None, location: str = "global",
                    method: str = "generateContent") -> str:
    """Build the REST URL for a Gemini model on the Gemini API or on Vertex AI.

    * ``ai_studio``: ``https://generativelanguage.googleapis.com/v1beta/models/{model}:{method}``.
    * ``vertex`` + ``global``: ``https://aiplatform.googleapis.com/v1/projects/{p}/locations/global/...``.
    * ``vertex`` + ``us``/``eu`` (multi-regions): ``https://aiplatform.{loc}.rep.googleapis.com/v1/...``.
    * ``vertex`` + a region: ``https://{loc}-aiplatform.googleapis.com/v1/projects/{p}/locations/{loc}/...``.

    Args:
        model: Model id, e.g. ``gemini-3.6-flash``.
        backend: ``ai_studio`` or ``vertex``.
        project: Google Cloud project id (Vertex only).
        location: Vertex location (``global`` by default: pay-as-you-go Gemini Flash is served there).
        method: REST method, ``generateContent`` by default.

    Returns:
        The URL (it never contains a key).

    Raises:
        ValueError: Unknown backend, or Vertex without a project.
    """
    if backend == "ai_studio":
        return f"{AI_STUDIO_BASE}/models/{model}:{method}"
    if backend != "vertex":
        raise ValueError(f"unknown Gemini backend {backend!r} (expected ai_studio or vertex)")
    if not project:
        raise ValueError("the Vertex AI backend needs a Google Cloud project (GOOGLE_CLOUD_PROJECT)")
    loc = (location or "global").strip().lower()
    if loc == "global":
        host = "aiplatform.googleapis.com"
    elif loc in VERTEX_MULTI_REGIONS:
        host = f"aiplatform.{loc}.rep.googleapis.com"
    else:
        host = f"{loc}-aiplatform.googleapis.com"
    return (f"https://{host}/{VERTEX_API_VERSION}/projects/{project}/locations/{loc}"
            f"/publishers/google/models/{model}:{method}")


def resolve_gemini_backend(s: LLMSettings) -> Literal["ai_studio", "vertex"]:
    """Resolve ``gemini_backend``: ``auto`` means Vertex AI when a Google Cloud project is configured, else AI Studio.

    Decision: ``auto`` keys off the project (``GOOGLE_CLOUD_PROJECT``) rather than off "running on Google Cloud",
    because the project is required to build a Vertex URL anyway and the same container then behaves the same way on
    a laptop (no project: API key) and on Cloud Run (project set by the deploy script: service account).

    Args:
        s: LLM settings.

    Returns:
        ``ai_studio`` or ``vertex``.
    """
    if s.gemini_backend == "auto":
        return "vertex" if s.vertex.project else "ai_studio"
    return s.gemini_backend


def _int_usage(meta: Any) -> dict[str, int]:
    """Keep only the integer token counts of a usage block (drops nested detail lists and strings).

    Args:
        meta: ``usageMetadata`` (Gemini) or ``usage`` (Sarvam).

    Returns:
        ``{name: count}``.
    """
    if not isinstance(meta, dict):
        return {}
    return {k: v for k, v in meta.items() if isinstance(v, int) and not isinstance(v, bool)}


def _strip_fences(text: str) -> str:
    """Remove a Markdown code fence around JSON, if a model added one despite JSON mode.

    Args:
        text: Model output.

    Returns:
        The inner text.
    """
    m = _FENCE.match(text.strip())
    return m.group(1) if m else text.strip()


# ---------------------------------------------------------------------------------------------- Vertex access tokens
def _adc_token() -> tuple[str, float]:
    """Get an access token from Application Default Credentials (``gcloud auth application-default login`` locally).

    Returns:
        (token, seconds until expiry).

    Raises:
        RuntimeError: google-auth is not installed.
        Exception: Whatever google-auth raises when no credentials are found or the refresh fails.
    """
    try:
        import google.auth
        import google.auth.transport.requests
    except ImportError as exc:  # the container may ship without google-auth; the metadata server needs only httpx
        raise RuntimeError("google-auth is not installed") from exc
    creds, _project = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
    creds.refresh(google.auth.transport.requests.Request())
    expiry = getattr(creds, "expiry", None)
    if expiry is None:
        return str(creds.token), 300.0
    exp = expiry if expiry.tzinfo else expiry.replace(tzinfo=UTC)  # google-auth uses naive UTC datetimes
    return str(creds.token), max(0.0, (exp - datetime.now(UTC)).total_seconds())


class GoogleAccessTokenProvider:
    """Thread-safe, cached OAuth access tokens for Vertex AI.

    Order: (1) the GCE/Cloud Run metadata server (the service account; 1 s timeout; skipped for the rest of the
    process once it has failed and ADC has worked instead, e.g. on a laptop); (2) Application Default Credentials via
    google-auth; else a clear ``RuntimeError`` (the chain then falls back to Sarvam) and the metadata server is asked
    again after ``METADATA_RETRY_S``. Tokens are cached until 60 s before expiry.

    Decision: ask the metadata server directly before google-auth, because on Cloud Run it is one local HTTP call
    with no extra dependency (google-auth and requests are optional), and google-auth would end up asking the same
    server anyway. The token is never logged; ``source`` records only where it came from.
    """

    def __init__(self, *, transport: httpx.BaseTransport | None = None,
                 adc_loader: Callable[[], tuple[str, float]] | None = None,
                 clock: Callable[[], float] = time.time, metadata_timeout_s: float = 1.0,
                 metadata_url: str = METADATA_TOKEN_URL) -> None:
        """Configure the provider (no network call here).

        Args:
            transport: httpx transport for the metadata request (tests inject a mock).
            adc_loader: Returns ``(token, seconds_to_expiry)`` from Application Default Credentials.
            clock: Wall-clock seconds (injectable for tests).
            metadata_timeout_s: Timeout for the metadata server.
            metadata_url: Metadata token URL.
        """
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires_at = 0.0
        self._metadata_usable = True
        self._metadata_retry_at = 0.0  # clock time before which a failed metadata server is not asked again
        self._adc_loader = adc_loader or _adc_token
        self._clock = clock
        self._metadata_url = metadata_url
        self._http = httpx.Client(timeout=httpx.Timeout(metadata_timeout_s), transport=transport)
        self.source = ""

    def __call__(self) -> str:
        """Return a valid access token, fetching a new one when the cached one is within 60 s of expiry.

        Returns:
            The bearer token.

        Raises:
            RuntimeError: No source could provide a token.
        """
        with self._lock:
            now = self._clock()
            if self._token and now < self._expires_at - 60:
                return self._token
            token, ttl, source = self._fetch()
            self._token, self._expires_at, self.source = token, now + ttl, source
            return token

    def _fetch(self) -> tuple[str, float, str]:
        """Fetch a fresh token from the metadata server, else from Application Default Credentials.

        Returns:
            (token, seconds to expiry, source name).

        Raises:
            RuntimeError: Both sources failed (the message names the reasons, never a token).
        """
        errors: list[str] = []
        metadata_failed = False
        if self._metadata_usable and self._clock() >= self._metadata_retry_at:
            try:
                r = self._http.get(self._metadata_url, headers={"Metadata-Flavor": "Google"})
                r.raise_for_status()
                j = r.json()
                return str(j["access_token"]), float(j.get("expires_in", 300)), "metadata"
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                metadata_failed = True
                errors.append(f"metadata server: {type(exc).__name__}")
        try:
            token, ttl = self._adc_loader()
            if metadata_failed:
                self._metadata_usable = False  # off Google Cloud: ADC is the token source from now on
            return token, float(ttl), "adc"
        except Exception as exc:  # noqa: BLE001 - google-auth raises several unrelated types; all mean "no token"
            errors.append(f"application default credentials: {type(exc).__name__}: {_short(str(exc), 160)}")
        if metadata_failed:
            # Decision: retry the metadata server after a short cool-down, over skipping it for good, because the
            # Cloud Run image has no google-auth (ADC can never stand in there), so one slow metadata answer at a cold
            # start would otherwise turn Vertex off for the life of the instance; the cool-down keeps a laptop with
            # neither source from paying the metadata timeout on every turn.
            self._metadata_retry_at = self._clock() + METADATA_RETRY_S
        raise RuntimeError("no Google Cloud access token for Vertex AI (" + "; ".join(errors) + "). On Cloud Run "
                           "check the service account; locally run `gcloud auth application-default login` or set "
                           "GEMINI_BACKEND=ai_studio.")


# --------------------------------------------------------------------------------------------------------- clients
class SarvamLLM:
    """Sarvam's OpenAI-compatible chat completions (``sarvam-105b-conversations``, reasoning off), the fallback."""

    URL = "https://api.sarvam.ai/v1/chat/completions"

    def __init__(self, ref: ModelRef, max_tokens: int = 300, temperature: float = 0.2, *, api_key: str | None = None,
                 transport: httpx.BaseTransport | None = None) -> None:
        """Configure the client (no network call).

        Args:
            ref: Model and timeout.
            max_tokens: Output cap (short turns: about 25 words).
            temperature: Low, for consistent phrasing.
            api_key: Key to use; None reads ``SARVAM_API_KEY`` from the environment at request time.
            transport: httpx transport (tests inject a mock).
        """
        self.ref, self.max_tokens, self.temperature = ref, max_tokens, temperature
        self._api_key = api_key
        # Decision: one persistent client per provider (keep-alive), because a fresh TLS handshake per turn
        # added seconds to the first reply in live tests; the warm connection keeps turns near 0.3-0.5 s.
        self._client = httpx.Client(timeout=httpx.Timeout(ref.timeout_s, connect=3.0), transport=transport)

    def chat(self, system: str, messages: list[dict[str, str]], tools: list[dict[str, Any]]) -> LLMResult:
        """Call the API once (no retries here; the chain decides what happens on failure).

        Args:
            system: System prompt.
            messages: Chat history.
            tools: Neutral tool declarations (sent as OpenAI-style function tools).

        Returns:
            The parsed result (text may be empty when only tools were called).

        Raises:
            RuntimeError: ``SARVAM_API_KEY`` is not set.
            LLMTruncatedError: The reply hit ``max_tokens`` without a tool call (never speak a cut sentence).
            httpx.HTTPError: On timeout or HTTP error.
        """
        key = self._api_key if self._api_key is not None else os.environ.get("SARVAM_API_KEY", "")
        if not key:
            raise RuntimeError("SARVAM_API_KEY is not set")
        body: dict[str, Any] = {"model": self.ref.model, "messages": [{"role": "system", "content": system}, *messages],
                                "max_tokens": self.max_tokens, "temperature": self.temperature}
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
        t0 = time.perf_counter()
        r = self._client.post(self.URL, json=body, headers={"api-subscription-key": key})
        r.raise_for_status()
        data = r.json()
        choice = data["choices"][0]
        msg = choice["message"]
        calls = []
        for tc in msg.get("tool_calls") or []:
            args = tc["function"].get("arguments") or "{}"
            parsed = json.loads(args) if isinstance(args, str) else args
            calls.append({"name": tc["function"]["name"], "arguments": parsed})
        if choice.get("finish_reason") == "length" and not calls:
            raise LLMTruncatedError(f"{self.ref.model} reply cut at max_tokens={self.max_tokens}")
        return LLMResult(text=(msg.get("content") or "").strip(), tool_calls=calls, provider=self.ref.model,
                         latency_s=time.perf_counter() - t0, usage=_int_usage(data.get("usage")))

    def close(self) -> None:
        """Close the keep-alive connection."""
        self._client.close()


class GeminiLLM:
    """Gemini ``generateContent`` with function calling, over the Gemini API (key) or Vertex AI (service account).

    One request body serves both backends; only the URL and the auth header differ. Request body:
    ``systemInstruction``, ``contents`` (see ``gemini_contents``), ``tools.functionDeclarations`` (canonical schema),
    and ``generationConfig`` with ``maxOutputTokens`` (reply budget + thinking allowance), ``thinkingConfig`` when a
    thinking level is configured, and ``temperature`` only for pre-Gemini-3 models.

    Thought signatures: the engine sends text-only history (no function-call parts), so no signature has to be
    echoed back; thought parts in replies are dropped.
    """

    def __init__(self, ref: ModelRef, max_tokens: int = 300, temperature: float = 0.2, *,
                 backend: Literal["ai_studio", "vertex"] = "ai_studio", project: str | None = None,
                 location: str = "global", api_key: str | None = None,
                 token_provider: Callable[[], str] | None = None,
                 transport: httpx.BaseTransport | None = None) -> None:
        """Configure the client (no network call; a Vertex token is fetched on the first request).

        Args:
            ref: Model, timeout and thinking level.
            max_tokens: Reply budget in tokens (the thinking allowance is added on top).
            temperature: Sent only to models that still honour it (``sampling_params_supported``).
            backend: ``ai_studio`` or ``vertex``.
            project: Google Cloud project (Vertex).
            location: Vertex location.
            api_key: Gemini API key; None reads ``GEMINI_API_KEY`` at request time (AI Studio only).
            token_provider: Returns a bearer token (Vertex); default ``GoogleAccessTokenProvider()``.
            transport: httpx transport (tests inject a mock).

        Raises:
            ValueError: Unknown backend, or Vertex without a project.
        """
        self.ref, self.max_tokens, self.temperature = ref, max_tokens, temperature
        self.backend = backend
        self.location = location
        self.url = gemini_endpoint(ref.model, backend=backend, project=project, location=location)
        self._api_key = api_key
        self._token_provider = token_provider
        if backend == "vertex" and token_provider is None:
            self._token_provider = GoogleAccessTokenProvider()
        # Decision: one persistent keep-alive client per instance, as for Sarvam (TLS handshakes cost seconds).
        self._client = httpx.Client(timeout=httpx.Timeout(ref.timeout_s, connect=3.0), transport=transport)

    def headers(self) -> dict[str, str]:
        """Auth header for the backend: ``x-goog-api-key`` (AI Studio) or ``Authorization: Bearer`` (Vertex).

        Returns:
            Headers to send (never logged).

        Raises:
            RuntimeError: No key (AI Studio) or no access token (Vertex).
        """
        if self.backend == "vertex":
            assert self._token_provider is not None  # set in __init__ for the vertex backend
            return {"Authorization": f"Bearer {self._token_provider()}"}
        key = self._api_key if self._api_key is not None else os.environ.get("GEMINI_API_KEY", "")
        if not key:
            raise RuntimeError("GEMINI_API_KEY is not set (Gemini API backend)")
        return {"x-goog-api-key": key}

    def build_body(self, system: str, messages: list[dict[str, str]], tools: list[dict[str, Any]] | None = None,
                   *, json_mode: bool = False, response_schema: dict[str, Any] | None = None,
                   max_tokens: int | None = None) -> dict[str, Any]:
        """Build the ``generateContent`` JSON body (identical for both backends).

        Args:
            system: System instruction.
            messages: Chat history.
            tools: Neutral tool declarations, or None.
            json_mode: Ask for ``application/json`` output.
            response_schema: Optional OpenAPI-subset schema for JSON mode (made canonical).
            max_tokens: Reply budget override (default: the instance's).

        Returns:
            The request body.
        """
        level = self.ref.thinking_level
        config: dict[str, Any] = {
            "maxOutputTokens": (self.max_tokens if max_tokens is None else max_tokens) + thinking_allowance(level)}
        if sampling_params_supported(self.ref.model):
            config["temperature"] = self.temperature
        if level:
            # Decision: the upper-case enum name ("MINIMAL"), as the google-genai SDK sends to both backends and as
            # Vertex documents it; the Gemini API also accepts it (verified live on 2026-12-09, see the tests' notes).
            config["thinkingConfig"] = {"thinkingLevel": level.upper()}
        if json_mode:
            config["responseMimeType"] = "application/json"
            if response_schema:
                config["responseSchema"] = canonical_schema(response_schema)
        body: dict[str, Any] = {"systemInstruction": {"parts": [{"text": system}]},
                                "contents": gemini_contents(messages), "generationConfig": config}
        if tools:
            decls = [{**t, "parameters": canonical_schema(t["parameters"])} if "parameters" in t else dict(t)
                     for t in tools]
            body["tools"] = [{"functionDeclarations": decls}]
        return body

    def parse(self, data: dict[str, Any]) -> tuple[str, list[dict[str, Any]], dict[str, int]]:
        """Parse a ``generateContent`` response.

        Text parts flagged ``"thought": true`` are dropped; ``functionCall`` parts become tool calls.

        Args:
            data: Response JSON.

        Returns:
            (text, tool calls, integer usage counts).

        Raises:
            GeminiResponseError: No candidates (prompt blocked) or a blocked finish reason.
            LLMTruncatedError: The reply hit ``maxOutputTokens`` without a tool call.
        """
        cands = data.get("candidates") or []
        if not cands:
            feedback = data.get("promptFeedback") or {}
            raise GeminiResponseError(f"no candidates (blockReason={feedback.get('blockReason') or 'none'})")
        cand = cands[0]
        finish = str(cand.get("finishReason") or "")
        if finish in BLOCKED_FINISH_REASONS:
            raise GeminiResponseError(f"reply blocked (finishReason={finish})")
        parts = (cand.get("content") or {}).get("parts") or []
        texts = [p["text"].strip() for p in parts
                 if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought")]
        text = " ".join(t for t in texts if t).strip()
        calls = [{"name": str(p["functionCall"].get("name") or ""), "arguments": p["functionCall"].get("args") or {}}
                 for p in parts if isinstance(p, dict) and isinstance(p.get("functionCall"), dict)]
        if finish == "MAX_TOKENS" and not calls:
            raise LLMTruncatedError(f"{self.ref.model} reply cut at maxOutputTokens (finishReason=MAX_TOKENS)")
        return text, calls, _int_usage(data.get("usageMetadata"))

    def _post(self, body: dict[str, Any]) -> tuple[dict[str, Any], float]:
        """POST the body and return the JSON with the elapsed time (auth included: it is part of the wait).

        Args:
            body: Request body.

        Returns:
            (response JSON, seconds).

        Raises:
            RuntimeError: Missing credentials.
            httpx.HTTPError: On timeout or HTTP error.
        """
        t0 = time.perf_counter()
        r = self._client.post(self.url, json=body, headers=self.headers())
        r.raise_for_status()
        return r.json(), time.perf_counter() - t0

    def chat(self, system: str, messages: list[dict[str, str]], tools: list[dict[str, Any]]) -> LLMResult:
        """Call ``generateContent`` once (no retries here; the chain decides what happens on failure).

        Args:
            system: System prompt.
            messages: Chat history (roles ``user``/``assistant``).
            tools: Neutral tool declarations.

        Returns:
            The parsed result (text may be empty when only tools were called).

        Raises:
            RuntimeError: Missing credentials.
            GeminiResponseError: Blocked or unusable reply.
            LLMTruncatedError: Reply cut at the token limit.
            httpx.HTTPError: On timeout or HTTP error.
        """
        data, dt = self._post(self.build_body(system, messages, tools))
        text, calls, usage = self.parse(data)
        return LLMResult(text=text, tool_calls=calls, provider=self.ref.model, latency_s=dt, usage=usage)

    def generate_json(self, system: str, prompt: str, response_schema: dict[str, Any] | None = None, *,
                      max_tokens: int | None = None) -> JSONResult:
        """Ask for a JSON answer (``responseMimeType: application/json``, optional ``responseSchema``): the judge.

        Args:
            system: System instruction.
            prompt: The single user message.
            response_schema: OpenAPI-subset schema the answer must follow.
            max_tokens: Reply budget override (the thinking allowance is added on top).

        Returns:
            The parsed JSON with timing and usage.

        Raises:
            GeminiResponseError: Blocked reply, empty reply or invalid JSON.
            LLMTruncatedError: Reply cut at the token limit.
            RuntimeError: Missing credentials.
            httpx.HTTPError: On timeout or HTTP error.
        """
        body = self.build_body(system, [{"role": "user", "content": prompt}], None, json_mode=True,
                               response_schema=response_schema, max_tokens=max_tokens)
        data, dt = self._post(body)
        text, _calls, usage = self.parse(data)
        if not text:
            raise GeminiResponseError("empty JSON reply")
        try:
            parsed = json.loads(_strip_fences(text))
        except json.JSONDecodeError as exc:
            raise GeminiResponseError(f"reply is not valid JSON: {_short(text, 120)}") from exc
        return JSONResult(data=parsed, text=text, provider=self.ref.model, latency_s=dt, usage=usage)

    def close(self) -> None:
        """Close the keep-alive connection."""
        self._client.close()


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


# ----------------------------------------------------------------------------------------------------------- chain
def _model_name(client: Any) -> str:
    """Model id of a client for logs (``ref.model`` when present, else the class name).

    Args:
        client: An LLM client.

    Returns:
        A short name.
    """
    ref = getattr(client, "ref", None)
    return str(getattr(ref, "model", "") or type(client).__name__)


def _exc_label(exc: BaseException) -> str:
    """Short, secret-free label of a failure for the chain's failure log.

    Args:
        exc: The exception.

    Returns:
        e.g. ``HTTPStatusError 429``, ``ReadTimeout`` or ``GeminiResponseError: reply blocked (...)``.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTPStatusError {exc.response.status_code}"
    if isinstance(exc, GeminiResponseError | LLMTruncatedError | RuntimeError | ValueError) and str(exc):
        return f"{type(exc).__name__}: {_short(str(exc), 120)}"
    return type(exc).__name__


def _usable(res: LLMResult) -> bool:
    """A result the engine can act on: some text or at least one tool call.

    Args:
        res: A result.

    Returns:
        True when usable.
    """
    return bool((res.text or "").strip()) or bool(res.tool_calls)


class LLMChain:
    """Primary, then fallback; returns None when every provider fails (decisions D05, D24).

    Two modes:

    * **Sequential** (``hedge_after_s`` None, or no fallback): the primary with ``retries`` extra attempts, then the
      fallback once. This is the original behaviour and runs in the caller's thread.
    * **Hedged** (``hedge_after_s`` set and a fallback present): the primary starts in a worker thread; if it has not
      succeeded after ``hedge_after_s`` seconds the fallback starts in parallel and the first usable answer wins; if
      the primary fails (or answers empty) earlier, the fallback starts at once; if both fail the chain returns None.
      ``retries`` does not apply here: a second, independent provider is a better bet than retrying one that just
      failed or stalled (quota and overload errors repeat). ``deadline_s`` caps the total wait.

    A losing request cannot be cancelled once it is running (sync httpx has no cancellation), so it finishes in the
    background on the pool and its result is discarded; it is billed like any request (a few paise).
    """

    def __init__(self, primary: LLMClient | None, fallback: LLMClient | None = None, retries: int = 1, *,
                 hedge_after_s: float | None = None, deadline_s: float | None = None,
                 executor: ThreadPoolExecutor | None = None) -> None:
        """Build the chain.

        Args:
            primary: First provider (None: no provider available; ``chat`` returns None).
            fallback: Second provider.
            retries: Extra attempts on the primary (sequential mode only).
            hedge_after_s: Start the fallback in parallel after this many seconds (None: sequential mode).
            deadline_s: Hard cap on the hedged wait in seconds (None: rely on the clients' own timeouts).
            executor: Thread pool for hedged requests (default: the module's shared pool).
        """
        self.primary, self.fallback, self.retries = primary, fallback, retries
        self.hedge_after_s, self.deadline_s = hedge_after_s, deadline_s
        self._executor = executor or _HEDGE_POOL
        self._lock = threading.Lock()
        self.failures: list[str] = []
        self.last_route = ""

    @property
    def available(self) -> bool:
        """True when at least one provider is configured."""
        return self.primary is not None

    @property
    def hedging(self) -> bool:
        """True when the chain runs in hedged mode."""
        return self.hedge_after_s is not None and self.fallback is not None and self.primary is not None

    def describe(self) -> str:
        """One-line description of the chain for start-up logs (models only, no secrets).

        Returns:
            e.g. ``gemini-3.6-flash -> (hedge 1.2 s) sarvam-105b-conversations``.
        """
        if self.primary is None:
            return "no LLM provider (scripted safe replies only)"
        if self.fallback is None:
            return _model_name(self.primary)
        link = f"(hedge {self.hedge_after_s:g} s)" if self.hedging else "(on failure)"
        return f"{_model_name(self.primary)} -> {link} {_model_name(self.fallback)}"

    def chat(self, system: str, messages: list[dict[str, str]], tools: list[dict[str, Any]]) -> LLMResult | None:
        """Get one answer from the chain.

        Args:
            system: System prompt.
            messages: Chat history.
            tools: Tools offered.

        Returns:
            A copy of the winning result with ``latency_s`` (whole chain), ``provider_latency_s``, ``hedged`` and
            ``route`` set, or None when every provider failed.
        """
        t0 = time.perf_counter()
        if self.primary is None:
            self._fail("no LLM provider configured")
            return self._done(None, "none (no provider)", t0)
        if not self.hedging:
            return self._sequential(system, messages, tools, t0)
        return self._hedged(system, messages, tools, t0)

    def _sequential(self, system: str, messages: list[dict[str, str]], tools: list[dict[str, Any]],
                    t0: float) -> LLMResult | None:
        """The original order: primary (with retries), then the fallback, in the caller's thread.

        Args:
            system: System prompt.
            messages: Chat history.
            tools: Tools offered.
            t0: Start time (perf_counter).

        Returns:
            The first result, or None.
        """
        assert self.primary is not None
        for attempt in range(1 + self.retries):
            try:
                res = self.primary.chat(system, messages, tools)
                return self._done(res, "primary" if attempt == 0 else f"primary (attempt {attempt + 1})", t0)
            except Exception as exc:  # noqa: BLE001 - any provider failure moves down the chain
                self._fail(f"primary attempt {attempt + 1}: {_exc_label(exc)}")
        if self.fallback is not None:
            try:
                return self._done(self.fallback.chat(system, messages, tools), "fallback (primary failed)", t0)
            except Exception as exc:  # noqa: BLE001
                self._fail(f"fallback: {_exc_label(exc)}")
        return self._done(None, "none (all providers failed)", t0)

    def _hedged(self, system: str, messages: list[dict[str, str]], tools: list[dict[str, Any]],
                t0: float) -> LLMResult | None:
        """Hedged request: primary first, fallback in parallel after the hedge delay or at once on an early failure.

        Decision: hedging (Dean and Barroso, "The Tail at Scale", CACM 2013) over a plain timeout-then-fallback,
        because a timeout must be long enough for a normal slow reply, so a stalled primary would cost the full
        timeout plus the fallback's time; the hedge costs at most the delay plus the fallback's time.

        Args:
            system: System prompt.
            messages: Chat history.
            tools: Tools offered.
            t0: Start time (perf_counter).

        Returns:
            The first usable result; else an empty-but-valid result if one arrived; else None.
        """
        assert self.primary is not None and self.fallback is not None and self.hedge_after_s is not None
        deadline = None if self.deadline_s is None else t0 + self.deadline_s
        running: dict[Future[LLMResult], str] = {
            self._executor.submit(self.primary.chat, system, messages, tools): "primary"}
        weak: tuple[LLMResult, str] | None = None  # an empty answer: used only if nothing better arrives
        hedged = False
        first_wait = self.hedge_after_s if self.deadline_s is None else min(self.hedge_after_s, self.deadline_s)
        done, _ = wait(list(running), timeout=max(0.0, first_wait))
        if done:
            fut = next(iter(done))
            running.pop(fut)
            try:
                res = fut.result()
                if _usable(res):
                    return self._done(res, "primary", t0)
                weak = (res, "primary (empty reply)")
                self._fail("primary: empty reply")
            except Exception as exc:  # noqa: BLE001 - any failure starts the fallback at once
                self._fail(f"primary: {_exc_label(exc)}")
        else:
            hedged = True  # the primary is still silent at the hedge delay: both legs now race
        running[self._executor.submit(self.fallback.chat, system, messages, tools)] = "fallback"
        while running:
            timeout = None if deadline is None else max(0.0, deadline - time.perf_counter())
            done, _ = wait(list(running), timeout=timeout, return_when=FIRST_COMPLETED)
            if not done:
                self._fail(f"deadline {self.deadline_s:g} s passed; still running: {', '.join(running.values())}")
                for fut in running:
                    fut.cancel()  # only cancels a request still queued; a running one finishes in the background
                break
            # On a tie the primary wins: it is the configured first choice.
            for fut in sorted(done, key=lambda f: running[f] != "primary"):
                who = running.pop(fut)
                try:
                    res = fut.result()
                except Exception as exc:  # noqa: BLE001
                    self._fail(f"{who}{' (hedged)' if hedged else ''}: {_exc_label(exc)}")
                    continue
                if not _usable(res):
                    self._fail(f"{who}: empty reply")
                    weak = weak or (res, f"{who} (empty reply)")
                    continue
                for other in running:
                    other.cancel()
                if hedged:
                    route = f"{who} (hedged)"
                else:
                    route = "fallback (primary failed)" if who == "fallback" else who
                return self._done(res, route, t0, hedged=hedged)
        if weak is not None:
            return self._done(weak[0], weak[1], t0, hedged=hedged)
        return self._done(None, "none (all providers failed)", t0, hedged=hedged)

    def _done(self, res: LLMResult | None, route: str, t0: float, *, hedged: bool = False) -> LLMResult | None:
        """Record the route and return a copy of the result with chain timing (the original is never mutated).

        Args:
            res: The winning result, or None.
            route: How it was obtained.
            t0: Start time (perf_counter).
            hedged: Whether both legs were in flight.

        Returns:
            The annotated copy, or None.
        """
        self.last_route = route
        if res is None:
            return None
        if not isinstance(res, LLMResult):  # a test double returning something else is passed through unchanged
            return res
        return dataclasses.replace(res, latency_s=time.perf_counter() - t0, provider_latency_s=res.latency_s,
                                   hedged=hedged, route=route)

    def _fail(self, msg: str) -> None:
        """Remember a failure (the last 200 are kept) and log it without any secret.

        Args:
            msg: Short failure description.
        """
        with self._lock:
            self.failures.append(msg)
            if len(self.failures) > 200:
                del self.failures[:-200]
        log.warning("LLM chain: %s", msg)


# -------------------------------------------------------------------------------------------------------- builders
def provider_unavailable_reason(ref: ModelRef, s: LLMSettings, env: Mapping[str, str] | None = None) -> str | None:
    """Why a provider cannot be used with the current credentials (None when it can).

    Checks names only: ``sarvam`` needs ``SARVAM_API_KEY``; ``gemini`` on the Gemini API needs ``GEMINI_API_KEY``;
    ``gemini`` on Vertex AI needs a project (the service-account token is fetched on the first request, so a missing
    service account surfaces as a request failure and the chain falls back).

    Args:
        ref: The provider/model.
        s: LLM settings (backend and Vertex project).
        env: Environment mapping (default ``os.environ``).

    Returns:
        A plain-language reason, or None.
    """
    env = os.environ if env is None else env
    if ref.provider == "sarvam":
        return None if env.get("SARVAM_API_KEY") else "SARVAM_API_KEY is not set"
    if resolve_gemini_backend(s) == "vertex":
        return None if s.vertex.project else "the Vertex AI backend needs a Google Cloud project (GOOGLE_CLOUD_PROJECT)"
    return None if env.get("GEMINI_API_KEY") else "GEMINI_API_KEY is not set (Gemini API backend)"


def make_client(ref: ModelRef, s: LLMSettings, *, env: Mapping[str, str] | None = None,
                transport: httpx.BaseTransport | None = None, token_provider: Callable[[], str] | None = None,
                max_tokens: int | None = None, temperature: float | None = None) -> SarvamLLM | GeminiLLM:
    """Construct one client for a ModelRef (no network call).

    Args:
        ref: Provider and model.
        s: LLM settings.
        env: Environment mapping for keys (default ``os.environ``).
        transport: httpx transport for every client (tests).
        token_provider: Vertex token provider (default: a new ``GoogleAccessTokenProvider``).
        max_tokens: Reply budget override (default ``s.max_tokens``).
        temperature: Temperature override (default ``s.temperature``).

    Returns:
        The client.
    """
    env = os.environ if env is None else env
    mt = s.max_tokens if max_tokens is None else max_tokens
    temp = s.temperature if temperature is None else temperature
    if ref.provider == "sarvam":
        return SarvamLLM(ref, mt, temp, api_key=env.get("SARVAM_API_KEY", ""), transport=transport)
    backend = resolve_gemini_backend(s)
    return GeminiLLM(ref, mt, temp, backend=backend, project=s.vertex.project, location=s.vertex.location,
                     api_key=env.get("GEMINI_API_KEY", "") if backend == "ai_studio" else None,
                     token_provider=token_provider, transport=transport)


def chain_deadline_s(primary: ModelRef, fallback: ModelRef | None, hedge_after_s: float | None) -> float | None:
    """Hard cap for a hedged chain: the slower leg plus ``DEADLINE_MARGIN_S`` (None in sequential mode).

    Args:
        primary: Primary model.
        fallback: Fallback model.
        hedge_after_s: Hedge delay.

    Returns:
        Seconds, or None.
    """
    if fallback is None or hedge_after_s is None:
        return None
    return round(max(primary.timeout_s, hedge_after_s + fallback.timeout_s) + DEADLINE_MARGIN_S, 3)


def _effective_chain(s: LLMSettings, env: Mapping[str, str]) -> tuple[ModelRef | None, ModelRef | None,
                                                                      float | None, list[str]]:
    """Decide which configured providers the chain will actually use (shared by ``build_chain`` and ``chain_plan``).

    Args:
        s: LLM settings.
        env: Environment mapping.

    Returns:
        (primary, fallback, hedge delay, warnings).
    """
    warnings: list[str] = []
    refs: list[ModelRef | None] = []
    for role, ref in (("primary", s.primary), ("fallback", s.fallback)):
        why = provider_unavailable_reason(ref, s, env) if ref is not None else None
        if ref is not None and why:
            warnings.append(f"LLM {role} {ref.provider}/{ref.model} skipped: {why}")
            ref = None
        refs.append(ref)
    primary, fallback = refs
    if primary is None and fallback is not None:
        warnings.append(f"LLM primary unavailable: {fallback.model} is promoted to primary (no hedging)")
        primary, fallback = fallback, None
    if primary is None:
        warnings.append("no LLM provider available: open-ended turns get the engine's scripted safe reply")
    hedge = s.hedge_after_s if fallback is not None else None
    return primary, fallback, hedge, warnings


def build_chain(s: LLMSettings, *, env: Mapping[str, str] | None = None, transport: httpx.BaseTransport | None = None,
                token_provider: Callable[[], str] | None = None) -> LLMChain:
    """The production chain from settings: Gemini primary, Sarvam hedged fallback (decision D24). No network call.

    A provider whose credentials are missing is skipped with a logged warning; when the primary is unavailable the
    fallback is promoted (and hedging is off); when nothing is available the chain's ``chat`` returns None, so the
    engine speaks its scripted safe reply.

    Args:
        s: LLM settings.
        env: Environment mapping for keys (default ``os.environ``; tests pass a dict).
        transport: httpx transport for every client (tests inject a mock).
        token_provider: Vertex token provider shared by Gemini clients (default: one ``GoogleAccessTokenProvider``).

    Returns:
        The chain.
    """
    env = os.environ if env is None else env
    primary_ref, fallback_ref, hedge, warnings = _effective_chain(s, env)
    for w in warnings:
        log.warning(w)
    refs = [r for r in (primary_ref, fallback_ref) if r is not None]
    if token_provider is None and resolve_gemini_backend(s) == "vertex" and any(r.provider == "gemini" for r in refs):
        token_provider = GoogleAccessTokenProvider()  # one cached token for every Gemini client of this chain
    primary: LLMClient | None = None
    fallback: LLMClient | None = None
    deadline: float | None = None
    if primary_ref is not None:
        primary = make_client(primary_ref, s, env=env, transport=transport, token_provider=token_provider)
        deadline = chain_deadline_s(primary_ref, fallback_ref, hedge)
    if fallback_ref is not None:
        fallback = make_client(fallback_ref, s, env=env, transport=transport, token_provider=token_provider)
    return LLMChain(primary, fallback, s.retries, hedge_after_s=hedge, deadline_s=deadline)


def build_judge(s: LLMSettings, *, env: Mapping[str, str] | None = None, ref: ModelRef | None = None,
                transport: httpx.BaseTransport | None = None, token_provider: Callable[[], str] | None = None,
                max_tokens: int = 2048, temperature: float = 0.0) -> GeminiLLM | None:
    """The offline evaluation judge from ``settings.llm.judge`` (a Gemini model with a higher thinking level).

    Args:
        s: LLM settings.
        env: Environment mapping for keys (default ``os.environ``).
        ref: Model override (default ``s.judge``), e.g. from the judge's ``--model`` option.
        transport: httpx transport (tests).
        token_provider: Vertex token provider.
        max_tokens: Reply budget for the JSON verdict (the thinking allowance is added on top).
        temperature: Sent only to pre-Gemini-3 models.

    Returns:
        The judge client, or None (with a logged warning) when no Gemini judge is configured or credentials are
        missing.
    """
    env = os.environ if env is None else env
    ref = ref or s.judge
    if ref is None:
        log.warning("no judge model configured (llm.judge)")
        return None
    if ref.provider != "gemini":
        log.warning("the judge must be a Gemini model (JSON mode); got %s/%s", ref.provider, ref.model)
        return None
    why = provider_unavailable_reason(ref, s, env)
    if why:
        log.warning("judge %s unavailable: %s", ref.model, why)
        return None
    client = make_client(ref, s, env=env, transport=transport, token_provider=token_provider, max_tokens=max_tokens,
                         temperature=temperature)
    assert isinstance(client, GeminiLLM)
    return client


def _ref_plan(ref: ModelRef | None, s: LLMSettings, env: Mapping[str, str]) -> dict[str, Any] | None:
    """Describe one configured model for the plan (no secrets).

    Args:
        ref: The model.
        s: LLM settings.
        env: Environment mapping.

    Returns:
        A JSON-friendly description, or None.
    """
    if ref is None:
        return None
    out: dict[str, Any] = {"provider": ref.provider, "model": ref.model, "timeout_s": ref.timeout_s,
                           "thinking_level": ref.thinking_level,
                           "unavailable_reason": provider_unavailable_reason(ref, s, env)}
    if ref.provider == "gemini":
        backend = resolve_gemini_backend(s)
        out["backend"] = backend
        try:
            out["endpoint"] = gemini_endpoint(ref.model, backend=backend, project=s.vertex.project,
                                              location=s.vertex.location)
        except ValueError as exc:
            out["endpoint"] = f"(not buildable: {exc})"
        out["temperature"] = s.temperature if sampling_params_supported(ref.model) else "model default"
        out["max_output_tokens"] = s.max_tokens + thinking_allowance(ref.thinking_level)
    else:
        out["endpoint"] = SarvamLLM.URL
        out["temperature"] = s.temperature
        out["max_output_tokens"] = s.max_tokens
    return out


def chain_plan(s: LLMSettings, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """What ``build_chain`` and ``build_judge`` would build right now, for preflight checks (no network, no secrets).

    Args:
        s: LLM settings.
        env: Environment mapping (default ``os.environ``).

    Returns:
        ``{"gemini_backend", "vertex", "configured": {...}, "effective": {...}, "warnings": [...], "judge": {...}}``.
    """
    env = os.environ if env is None else env
    primary, fallback, hedge, warnings = _effective_chain(s, env)
    return {
        "gemini_backend": resolve_gemini_backend(s),
        "vertex": {"project": s.vertex.project, "location": s.vertex.location},
        "configured": {"primary": _ref_plan(s.primary, s, env), "fallback": _ref_plan(s.fallback, s, env),
                       "hedge_after_s": s.hedge_after_s, "retries": s.retries},
        "effective": {"primary": primary.model if primary else None, "fallback": fallback.model if fallback else None,
                      "hedge_after_s": hedge,
                      "deadline_s": chain_deadline_s(primary, fallback, hedge) if primary else None},
        "warnings": warnings,
        "judge": _ref_plan(s.judge, s, env),
    }
