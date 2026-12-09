"""LLM layer tests: Gemini requests, responses, Vertex tokens, the hedged chain and the builders.

Covers Gemini request building on both backends, response parsing, Vertex tokens, the hedged chain, the
credential-aware builders and the provider-error helpers. Offline: every HTTP exchange goes through
``httpx.MockTransport`` and every key or token is a fake value made up in the test.

REQ: D05, D24 (Gemini primary with a hedged Sarvam fallback), FR-12 (safe failure), compliance (secrets).
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from telecaller.config import LLMSettings, ModelRef, VertexSettings
from telecaller.dialogue.prompts import TOOLS
from telecaller.providers import llm
from telecaller.providers.llm import (
    THINKING_ALLOWANCE,
    GeminiLLM,
    GeminiResponseError,
    GoogleAccessTokenProvider,
    LLMChain,
    LLMResult,
    LLMTruncatedError,
    RateLimitedError,
    SarvamLLM,
    ScriptedLLM,
    build_chain,
    build_judge,
    call_with_retries,
    chain_plan,
    error_info,
    gemini_endpoint,
)

FAKE_KEY = "test-key-not-a-real-key"  # made up for these tests; never a real credential
GEMINI = ModelRef(provider="gemini", model="gemini-3.6-flash", timeout_s=3.0, thinking_level="minimal")
SARVAM = ModelRef(provider="sarvam", model="sarvam-105b-conversations", timeout_s=2.5)


def llm_settings(**update: Any) -> LLMSettings:
    """Explicit chain settings (independent of the YAML file), with optional overrides.

    Args:
        **update: Fields to override.

    Returns:
        The settings.
    """
    base = LLMSettings(primary=GEMINI, fallback=SARVAM, retries=0, hedge_after_s=1.2, gemini_backend="auto",
                       vertex=VertexSettings(project=None, location="global"),
                       judge=ModelRef(provider="gemini", model="gemini-3.6-flash", timeout_s=60.0,
                                      thinking_level="medium"),
                       max_tokens=300, temperature=0.2)
    return base.model_copy(update=update)


class Recorder:
    """httpx MockTransport handler that records requests and replays canned responses (the last one repeats)."""

    def __init__(self, *responses: httpx.Response | Callable[[httpx.Request], httpx.Response]) -> None:
        """Queue responses.

        Args:
            *responses: Responses, or callables building one from the request.
        """
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Record the request and return the next response.

        Args:
            request: The outgoing request.

        Returns:
            The canned response.
        """
        self.requests.append(request)
        nxt = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        return nxt(request) if callable(nxt) else nxt

    @property
    def transport(self) -> httpx.MockTransport:
        """The transport to inject into a client."""
        return httpx.MockTransport(self)

    def body(self, i: int = -1) -> dict[str, Any]:
        """JSON body of a recorded request.

        Args:
            i: Request index.

        Returns:
            The parsed body.
        """
        return json.loads(self.requests[i].content)


def gemini_reply(parts: list[dict[str, Any]], finish: str = "STOP") -> httpx.Response:
    """A Gemini ``generateContent`` 200 response.

    Args:
        parts: Candidate content parts.
        finish: Finish reason.

    Returns:
        The response.
    """
    return httpx.Response(200, json={
        "candidates": [{"content": {"role": "model", "parts": parts}, "finishReason": finish}],
        "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 5, "totalTokenCount": 17,
                          "promptTokensDetails": [{"modality": "TEXT", "tokenCount": 12}], "serviceTier": "standard"}})


def google_error(code: int, status: str, *, retry: str | None = None, quota_id: str = "",
                 metric: str = "") -> httpx.Response:
    """A Google-style error response with optional RetryInfo and QuotaFailure details.

    Args:
        code: HTTP status.
        status: Google status word.
        retry: ``retryDelay`` value such as ``"41s"``.
        quota_id: Quota id for a QuotaFailure violation.
        metric: Quota metric for a QuotaFailure violation.

    Returns:
        The response (with a request attached so ``raise_for_status`` works).
    """
    details: list[dict[str, Any]] = []
    if quota_id or metric:
        details.append({"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                        "violations": [{"quotaMetric": metric, "quotaId": quota_id}]})
    if retry:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry})
    return httpx.Response(code, json={"error": {"code": code, "message": f"{status} for test", "status": status,
                                                "details": details}},
                          request=httpx.Request("POST", "https://example.test/v1"))


def gemini_client(rec: Recorder, ref: ModelRef = GEMINI, **kw: Any) -> GeminiLLM:
    """A Gemini Developer API client wired to a recorder, with a fake key.

    Args:
        rec: The recorder.
        ref: Model reference.
        **kw: Extra constructor arguments.

    Returns:
        The client.
    """
    kw.setdefault("api_key", FAKE_KEY)
    return GeminiLLM(ref, 300, 0.2, transport=rec.transport, **kw)


# ------------------------------------------------------------------------------------------- endpoints and headers
def test_D24_ai_studio_endpoint() -> None:
    """The Gemini API URL carries the model and method, and never a key."""
    assert gemini_endpoint("gemini-3.6-flash", backend="ai_studio") == (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.6-flash:generateContent")


def test_D24_vertex_global_endpoint() -> None:
    """Vertex ``global`` uses the location-less host (pay-as-you-go Gemini Flash is served there)."""
    assert gemini_endpoint("gemini-3.6-flash", backend="vertex", project="demo-proj", location="global") == (
        "https://aiplatform.googleapis.com/v1/projects/demo-proj/locations/global/publishers/google/models/"
        "gemini-3.6-flash:generateContent")


def test_D24_vertex_regional_endpoint() -> None:
    """A single region uses the ``{loc}-aiplatform`` host and the same location in the path."""
    assert gemini_endpoint("gemini-3.6-flash", backend="vertex", project="demo-proj", location="asia-south1") == (
        "https://asia-south1-aiplatform.googleapis.com/v1/projects/demo-proj/locations/asia-south1/publishers/"
        "google/models/gemini-3.6-flash:generateContent")


def test_D24_vertex_multi_region_endpoint() -> None:
    """The ``us``/``eu`` multi-regions use the ``aiplatform.{loc}.rep.googleapis.com`` host."""
    url = gemini_endpoint("gemini-3.6-flash", backend="vertex", project="demo-proj", location="eu")
    assert url.startswith("https://aiplatform.eu.rep.googleapis.com/v1/projects/demo-proj/locations/eu/")


def test_D24_vertex_without_project_is_rejected() -> None:
    """A Vertex URL cannot be built without a Google Cloud project; an unknown backend is rejected too."""
    with pytest.raises(ValueError, match="project"):
        gemini_endpoint("gemini-3.6-flash", backend="vertex", project=None)
    with pytest.raises(ValueError, match="backend"):
        gemini_endpoint("gemini-3.6-flash", backend="openai")


def test_D24_ai_studio_request_sends_key_header_only() -> None:
    """The Gemini API request authenticates with ``x-goog-api-key`` (fake key) and sends no bearer token."""
    rec = Recorder(gemini_reply([{"text": "OK"}]))
    gemini_client(rec).chat("sys", [{"role": "user", "content": "hi"}], [])
    req = rec.requests[0]
    assert str(req.url) == gemini_endpoint("gemini-3.6-flash", backend="ai_studio")
    assert req.headers["x-goog-api-key"] == FAKE_KEY
    assert "authorization" not in req.headers
    assert FAKE_KEY not in str(req.url)


def test_D24_vertex_request_sends_bearer_token_only() -> None:
    """The Vertex request authenticates with the service-account token and sends no API key."""
    rec = Recorder(gemini_reply([{"text": "OK"}]))
    client = GeminiLLM(GEMINI, backend="vertex", project="demo-proj", token_provider=lambda: "fake-token",
                       transport=rec.transport)
    client.chat("sys", [{"role": "user", "content": "hi"}], [])
    req = rec.requests[0]
    assert str(req.url).startswith("https://aiplatform.googleapis.com/v1/projects/demo-proj/locations/global/")
    assert req.headers["authorization"] == "Bearer fake-token"
    assert "x-goog-api-key" not in req.headers


def test_D24_both_backends_send_the_same_body() -> None:
    """Only the URL and the auth header differ between backends; the JSON body is identical."""
    a = GeminiLLM(GEMINI, api_key=FAKE_KEY)
    v = GeminiLLM(GEMINI, backend="vertex", project="demo-proj", token_provider=lambda: "fake-token")
    msgs = [{"role": "assistant", "content": "Namaste"}, {"role": "user", "content": "haan ji"}]
    assert a.build_body("sys", msgs, TOOLS) == v.build_body("sys", msgs, TOOLS)


def test_D24_missing_key_fails_before_any_request() -> None:
    """No key: the client raises at once (the chain falls back without a wasted round trip)."""
    rec = Recorder(gemini_reply([{"text": "OK"}]))
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        gemini_client(rec, api_key="").chat("sys", [{"role": "user", "content": "hi"}], [])
    assert rec.requests == []


# ------------------------------------------------------------------------------------------- request body details
def test_D24_minimal_thinking_gets_no_allowance_and_no_temperature() -> None:
    """``minimal``: thinkingConfig in the canonical upper case, the plain reply budget, no temperature (Gemini 3)."""
    cfg = GeminiLLM(GEMINI, api_key=FAKE_KEY).build_body("s", [{"role": "user", "content": "x"}])["generationConfig"]
    assert cfg == {"maxOutputTokens": 300, "thinkingConfig": {"thinkingLevel": "MINIMAL"}}


@pytest.mark.parametrize("level", ["low", "medium", "high"])
def test_D24_thinking_allowance_added_for_real_thinking_levels(level: str) -> None:
    """Thoughts count against maxOutputTokens, so low/medium/high add their allowance on top of the reply budget.

    Args:
        level: Thinking level under test.
    """
    ref = GEMINI.model_copy(update={"thinking_level": level})
    cfg = GeminiLLM(ref, api_key=FAKE_KEY).build_body("s", [{"role": "user", "content": "x"}])["generationConfig"]
    assert cfg["maxOutputTokens"] == 300 + THINKING_ALLOWANCE[level]
    assert THINKING_ALLOWANCE[level] > 0
    assert cfg["thinkingConfig"] == {"thinkingLevel": level.upper()}


def test_D24_no_thinking_level_means_no_thinking_config() -> None:
    """Without a configured level the model default applies and no thinkingConfig is sent."""
    ref = GEMINI.model_copy(update={"thinking_level": None})
    cfg = GeminiLLM(ref, api_key=FAKE_KEY).build_body("s", [{"role": "user", "content": "x"}])["generationConfig"]
    assert "thinkingConfig" not in cfg and cfg["maxOutputTokens"] == 300


def test_D24_temperature_only_for_models_that_honour_it() -> None:
    """Gemini 3+ ignores temperature (Google's guide says remove it); older models still receive it."""
    old = GeminiLLM(ModelRef(provider="gemini", model="gemini-2.5-flash"), temperature=0.2, api_key=FAKE_KEY)
    new = GeminiLLM(ModelRef(provider="gemini", model="gemini-3.5-flash-lite"), temperature=0.2, api_key=FAKE_KEY)
    msgs = [{"role": "user", "content": "x"}]
    assert old.build_body("s", msgs)["generationConfig"]["temperature"] == 0.2
    assert "temperature" not in new.build_body("s", msgs)["generationConfig"]


def test_D24_tool_schemas_are_canonical_and_names_kept() -> None:
    """Function declarations get upper-case schema types; property names and enum values are untouched."""
    tools = [*TOOLS, {"name": "t", "description": "d", "parameters": {
        "type": "object", "properties": {"type": {"type": "string", "enum": ["add", "set"]}}}}]
    decls = GeminiLLM(GEMINI, api_key=FAKE_KEY).build_body(
        "s", [{"role": "user", "content": "x"}], tools)["tools"][0]["functionDeclarations"]
    upd = next(d for d in decls if d["name"] == "update_order_line")["parameters"]
    assert upd["type"] == "OBJECT" and upd["properties"]["qty"]["type"] == "INTEGER"
    assert upd["properties"]["action"]["enum"] == ["add", "set", "remove"]
    custom = decls[-1]["parameters"]
    assert custom["properties"]["type"] == {"type": "STRING", "enum": ["add", "set"]}
    assert TOOLS[0]["parameters"]["type"] == "object"  # the engine's own declarations are not mutated


def test_D24_contents_alternate_roles_and_skip_empty_messages() -> None:
    """Assistant turns become ``model``; consecutive same-role turns merge; empty turns are dropped."""
    msgs = [{"role": "assistant", "content": "Namaste!"}, {"role": "user", "content": "haan"},
            {"role": "user", "content": "boliye"}, {"role": "assistant", "content": "  "},
            {"role": "user", "content": "Parachute"}]
    assert llm.gemini_contents(msgs) == [
        {"role": "model", "parts": [{"text": "Namaste!"}]},
        {"role": "user", "parts": [{"text": "haan"}, {"text": "boliye"}, {"text": "Parachute"}]}]
    with pytest.raises(ValueError):
        llm.gemini_contents([{"role": "user", "content": ""}])


# ------------------------------------------------------------------------------------------------ response parsing
def test_D24_thought_parts_are_never_spoken() -> None:
    """Parts flagged ``thought: true`` are dropped; the reply keeps only the answer text."""
    rec = Recorder(gemini_reply([{"text": "Let me think about the cart...", "thought": True},
                                 {"text": "Ji, Parachute 200 ml ke 10 pieces."}]))
    res = gemini_client(rec).chat("s", [{"role": "user", "content": "x"}], [])
    assert res.text == "Ji, Parachute 200 ml ke 10 pieces." and res.tool_calls == []
    assert res.provider == "gemini-3.6-flash"


def test_D24_function_calls_and_integer_usage_are_parsed() -> None:
    """``functionCall`` parts become tool calls; usage keeps integer counts only."""
    rec = Recorder(gemini_reply([{"functionCall": {"name": "schedule_callback", "args": {"time_text": "kal 5 baje"}},
                                  "thoughtSignature": "c2ln"}, {"text": "Theek hai."}]))
    res = gemini_client(rec).chat("s", [{"role": "user", "content": "x"}], TOOLS)
    assert res.tool_calls == [{"name": "schedule_callback", "arguments": {"time_text": "kal 5 baje"}}]
    assert res.text == "Theek hai."
    assert res.usage == {"promptTokenCount": 12, "candidatesTokenCount": 5, "totalTokenCount": 17}


def test_D24_blocked_prompt_raises() -> None:
    """No candidates (prompt blocked): the client raises so the chain falls back."""
    rec = Recorder(httpx.Response(200, json={"promptFeedback": {"blockReason": "SAFETY"}}))
    with pytest.raises(GeminiResponseError, match="SAFETY"):
        gemini_client(rec).chat("s", [{"role": "user", "content": "x"}], [])


def test_D24_blocked_reply_raises() -> None:
    """A candidate stopped for safety is never used, even with partial text."""
    rec = Recorder(gemini_reply([{"text": "partial"}], finish="SAFETY"))
    with pytest.raises(GeminiResponseError, match="finishReason=SAFETY"):
        gemini_client(rec).chat("s", [{"role": "user", "content": "x"}], [])


def test_D24_truncated_reply_raises_but_tool_call_survives() -> None:
    """MAX_TOKENS without a tool call raises (a cut sentence is never spoken); a complete tool call is kept."""
    rec = Recorder(gemini_reply([{"text": "Parachute 200 ml ka rate"}], finish="MAX_TOKENS"))
    with pytest.raises(LLMTruncatedError):
        gemini_client(rec).chat("s", [{"role": "user", "content": "x"}], [])
    rec2 = Recorder(gemini_reply([{"functionCall": {"name": "end_call", "args": {"summary": "done"}}}],
                                 finish="MAX_TOKENS"))
    assert gemini_client(rec2).chat("s", [{"role": "user", "content": "x"}], TOOLS).tool_calls[0]["name"] == "end_call"


def test_D24_http_error_surfaces_as_httpx_error() -> None:
    """An HTTP 503 raises ``httpx.HTTPStatusError`` (the chain or the offline retry helper decides what next)."""
    rec = Recorder(httpx.Response(503, json={"error": {"code": 503, "status": "UNAVAILABLE", "message": "busy"}}))
    with pytest.raises(httpx.HTTPStatusError):
        gemini_client(rec).chat("s", [{"role": "user", "content": "x"}], [])


def test_D18_generate_json_requests_json_with_schema_and_parses() -> None:
    """JSON mode sets the MIME type and a canonical schema, and returns the parsed object."""
    rec = Recorder(gemini_reply([{"text": '{"score": 4, "reason": "warm"}'}]))
    schema = {"type": "object", "properties": {"score": {"type": "integer"}, "reason": {"type": "string"}}}
    out = gemini_client(rec, GEMINI.model_copy(update={"thinking_level": "medium"})).generate_json(
        "judge", "transcript", schema, max_tokens=2048)
    assert out.data == {"score": 4, "reason": "warm"}
    cfg = rec.body()["generationConfig"]
    assert cfg["responseMimeType"] == "application/json"
    assert cfg["responseSchema"]["properties"]["score"] == {"type": "INTEGER"}
    assert cfg["maxOutputTokens"] == 2048 + THINKING_ALLOWANCE["medium"]
    assert "tools" not in rec.body()


def test_D18_generate_json_rejects_invalid_json_and_strips_fences() -> None:
    """Invalid JSON raises; a stray Markdown fence around valid JSON is tolerated."""
    with pytest.raises(GeminiResponseError, match="not valid JSON"):
        gemini_client(Recorder(gemini_reply([{"text": "score: 4"}]))).generate_json("j", "t")
    fenced = Recorder(gemini_reply([{"text": '```json\n{"ok": true}\n```'}]))
    assert gemini_client(fenced).generate_json("j", "t").data == {"ok": True}


def test_D24_sarvam_request_and_truncation() -> None:
    """Sarvam gets its key header and OpenAI-style tools; a reply cut at max_tokens without a tool call raises."""
    ok = Recorder(httpx.Response(200, json={"choices": [{"message": {"content": " Ji. ", "tool_calls": [
        {"function": {"name": "end_call", "arguments": '{"summary": "x"}'}}]}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 3, "completion_tokens_details": {}}}))
    res = SarvamLLM(SARVAM, api_key=FAKE_KEY, transport=ok.transport).chat("s", [{"role": "user", "content": "x"}],
                                                                            TOOLS)
    assert ok.requests[0].headers["api-subscription-key"] == FAKE_KEY
    assert ok.body()["tools"][0]["type"] == "function"
    assert res.text == "Ji." and res.tool_calls == [{"name": "end_call", "arguments": {"summary": "x"}}]
    assert res.usage == {"prompt_tokens": 9, "completion_tokens": 3}
    cut = Recorder(httpx.Response(200, json={"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}))
    with pytest.raises(LLMTruncatedError):
        SarvamLLM(SARVAM, api_key=FAKE_KEY, transport=cut.transport).chat("s", [{"role": "user", "content": "x"}], [])


# ------------------------------------------------------------------------------------------------- Vertex tokens
def test_D24_token_provider_uses_metadata_server_and_caches() -> None:
    """On Cloud Run the token comes from the metadata server once and is reused until near expiry."""
    rec = Recorder(httpx.Response(200, json={"access_token": "meta-token", "expires_in": 3600}))
    now = [1000.0]
    tp = GoogleAccessTokenProvider(transport=rec.transport, clock=lambda: now[0],
                                   adc_loader=lambda: pytest.fail("ADC must not be used"))
    assert tp() == "meta-token" and tp() == "meta-token"
    assert len(rec.requests) == 1 and rec.requests[0].headers["metadata-flavor"] == "Google"
    assert tp.source == "metadata"
    now[0] += 3600 - 59  # inside the 60 s safety margin: refresh
    tp()
    assert len(rec.requests) == 2


def test_D24_token_provider_falls_back_to_adc_and_skips_metadata_after() -> None:
    """Off Google Cloud the metadata server fails once; Application Default Credentials take over from then on."""
    rec = Recorder(lambda req: (_ for _ in ()).throw(httpx.ConnectError("no metadata server", request=req)))
    now = [0.0]
    tp = GoogleAccessTokenProvider(transport=rec.transport, clock=lambda: now[0], adc_loader=lambda: ("adc-token",
                                                                                                         3600.0))
    assert tp() == "adc-token" and tp.source == "adc"
    now[0] += 4000
    assert tp() == "adc-token"
    assert len(rec.requests) == 1  # the metadata server is not asked again


def test_D24_transient_metadata_failure_does_not_disable_vertex_for_good() -> None:
    """One failed metadata request must not disable Vertex for good when ADC cannot stand in (the Cloud Run image).

    The Cloud Run image has no google-auth, so the metadata server is the only token source there; after a failure
    it is asked again once a short cool-down has passed. Otherwise one cold-start timeout would fail every later
    Gemini turn at once, and the chain would silently run on the fallback for the rest of the call.
    """
    state = {"fail": True}

    def metadata(req: httpx.Request) -> httpx.Response:
        """Time out once (cold start), then answer normally.

        Args:
            req: The token request.

        Returns:
            A token response (after the first, failing request).
        """
        if state["fail"]:
            state["fail"] = False
            raise httpx.ConnectTimeout("metadata server slow at cold start", request=req)
        return httpx.Response(200, json={"access_token": "meta-token", "expires_in": 3600})

    def no_google_auth() -> tuple[str, float]:
        """The container ships without google-auth, so ADC can never provide a token there."""
        raise RuntimeError("google-auth is not installed")

    rec = Recorder(metadata)
    now = [1000.0]
    tp = GoogleAccessTokenProvider(transport=rec.transport, clock=lambda: now[0], adc_loader=no_google_auth)
    with pytest.raises(RuntimeError):
        tp()  # this turn falls back to Sarvam
    with pytest.raises(RuntimeError):
        tp()  # inside the cool-down: the metadata server is not hammered on every turn
    assert len(rec.requests) == 1
    now[0] += 60  # after the cool-down the metadata server is asked again and Vertex works
    assert tp() == "meta-token" and tp.source == "metadata"
    assert len(rec.requests) == 2


def test_D24_token_provider_without_any_source_raises_clear_error() -> None:
    """No metadata server and no ADC: a RuntimeError that says how to fix it (and the chain falls back)."""
    rec = Recorder(httpx.Response(404, text="not found"))

    def no_adc() -> tuple[str, float]:
        """Simulate missing Application Default Credentials."""
        raise OSError("could not find default credentials")

    with pytest.raises(RuntimeError, match="application-default login"):
        GoogleAccessTokenProvider(transport=rec.transport, adc_loader=no_adc)()


# ---------------------------------------------------------------------------------------------------- the chain
class FakeLLM:
    """Test double: optionally waits (gate or delay), then returns a result or raises; counts calls."""

    def __init__(self, result: LLMResult | None = None, exc: BaseException | None = None, delay_s: float = 0.0,
                 gate: threading.Event | None = None, name: str = "fake") -> None:
        """Configure the double.

        Args:
            result: Result to return.
            exc: Exception to raise instead.
            delay_s: Seconds to sleep first.
            gate: Event to wait for first (at most 5 s).
            name: Model name reported in logs.
        """
        self.ref = ModelRef(provider="gemini", model=name)
        self.result, self.exc, self.delay_s, self.gate = result, exc, delay_s, gate
        self.calls = 0

    def chat(self, system: str, messages: list[dict[str, str]], tools: list[dict[str, Any]]) -> LLMResult:
        """Wait as configured, then answer or fail.

        Args:
            system: Ignored.
            messages: Ignored.
            tools: Ignored.

        Returns:
            The configured result.
        """
        self.calls += 1
        if self.gate is not None:
            self.gate.wait(timeout=5)
        if self.delay_s:
            time.sleep(self.delay_s)
        if self.exc is not None:
            raise self.exc
        assert self.result is not None
        return self.result


@pytest.fixture()
def gate() -> Iterator[threading.Event]:
    """An event that blocks a fake provider until the test ends (then releases the worker thread).

    Yields:
        The event.
    """
    ev = threading.Event()
    yield ev
    ev.set()


def ask(chain: LLMChain) -> LLMResult | None:
    """One chat call with a trivial prompt.

    Args:
        chain: The chain.

    Returns:
        The chain's answer.
    """
    return chain.chat("sys", [{"role": "user", "content": "hi"}], [])


def test_D24_hedge_slow_primary_lets_fallback_win(gate: threading.Event) -> None:
    """Primary silent past the hedge delay: the fallback starts in parallel and its answer is used."""
    primary = FakeLLM(LLMResult(text="late"), gate=gate, name="gemini")
    fallback = FakeLLM(LLMResult(text="Ji, bataiye.", provider="sarvam"), name="sarvam")
    chain = LLMChain(primary, fallback, retries=0, hedge_after_s=0.05, deadline_s=4.0)
    t0 = time.perf_counter()
    res = ask(chain)
    assert res is not None and res.text == "Ji, bataiye."
    assert (res.hedged, res.route, chain.last_route) == (True, "fallback (hedged)", "fallback (hedged)")
    assert time.perf_counter() - t0 < 2.0
    assert res.latency_s >= 0.05  # the chain reports the whole wait, hedge delay included


def test_D24_hedge_fast_primary_never_calls_fallback() -> None:
    """Primary answers before the hedge delay: the fallback is never started."""
    fallback = FakeLLM(LLMResult(text="unused"))
    chain = LLMChain(FakeLLM(LLMResult(text="Namaste ji")), fallback, retries=0, hedge_after_s=5.0)
    res = ask(chain)
    assert res is not None and (res.text, res.hedged, res.route) == ("Namaste ji", False, "primary")
    assert fallback.calls == 0


def test_D24_hedge_failing_primary_starts_fallback_at_once() -> None:
    """Primary fails early: the fallback starts immediately, without waiting for the hedge delay."""
    chain = LLMChain(FakeLLM(exc=TimeoutError()), FakeLLM(LLMResult(text="fallback")), retries=0,
                     hedge_after_s=10.0)
    t0 = time.perf_counter()
    res = ask(chain)
    assert res is not None and res.text == "fallback"
    assert (res.hedged, res.route) == (False, "fallback (primary failed)")
    assert time.perf_counter() - t0 < 2.0
    assert chain.failures == ["primary: TimeoutError"]


def test_D24_hedge_primary_still_wins_when_fallback_fails() -> None:
    """Both legs in flight and the fallback fails: the slower primary's answer is still used."""
    chain = LLMChain(FakeLLM(LLMResult(text="primary"), delay_s=0.2), FakeLLM(exc=ConnectionError()), retries=0,
                     hedge_after_s=0.05)
    res = ask(chain)
    assert res is not None and (res.text, res.route, res.hedged) == ("primary", "primary (hedged)", True)


def test_D24_FR12_hedge_both_fail_returns_none() -> None:
    """Both providers fail: None, so the engine speaks the scripted safe reply and offers a callback."""
    err = httpx.HTTPStatusError("503", request=httpx.Request("POST", "https://x.test"),
                                response=httpx.Response(503))
    chain = LLMChain(FakeLLM(exc=err, delay_s=0.1), FakeLLM(exc=TimeoutError()), retries=0, hedge_after_s=0.02)
    assert ask(chain) is None
    assert chain.last_route == "none (all providers failed)"
    assert "primary (hedged): HTTPStatusError 503" in chain.failures
    assert "fallback (hedged): TimeoutError" in chain.failures


def test_D24_hedge_deadline_caps_the_wait(gate: threading.Event) -> None:
    """Both legs stall: the chain gives up at its deadline instead of leaving the retailer in silence."""
    chain = LLMChain(FakeLLM(LLMResult(text="a"), gate=gate), FakeLLM(LLMResult(text="b"), gate=gate), retries=0,
                     hedge_after_s=0.02, deadline_s=0.3)
    t0 = time.perf_counter()
    assert ask(chain) is None
    assert time.perf_counter() - t0 < 2.0
    assert any(f.startswith("deadline 0.3 s passed") for f in chain.failures)


def test_D24_hedge_empty_reply_does_not_beat_a_real_answer() -> None:
    """An empty primary reply starts the fallback, whose real answer wins; all-empty returns the empty reply."""
    chain = LLMChain(FakeLLM(LLMResult(text="")), FakeLLM(LLMResult(text="Ji?")), retries=0, hedge_after_s=5.0)
    res = ask(chain)
    assert res is not None and res.text == "Ji?"
    both_empty = LLMChain(FakeLLM(LLMResult(text="")), FakeLLM(LLMResult(text=" ")), retries=0, hedge_after_s=5.0)
    res2 = ask(both_empty)
    assert res2 is not None and res2.route == "primary (empty reply)"


def test_D05_sequential_mode_unchanged() -> None:
    """Without a hedge: primary attempts (1 + retries) in order, then the fallback, in the caller's thread."""
    primary = ScriptedLLM()  # nothing queued: raises TimeoutError, like an outage
    fallback = ScriptedLLM([LLMResult(text="fallback answer", provider="sarvam")])
    chain = LLMChain(primary, fallback, retries=1)
    res = ask(chain)
    assert res is not None and res.text == "fallback answer" and res.route == "fallback (primary failed)"
    assert len(primary.calls) == 2 and len(fallback.calls) == 1
    assert chain.failures == ["primary attempt 1: TimeoutError", "primary attempt 2: TimeoutError"]
    assert LLMChain(ScriptedLLM(), ScriptedLLM(), retries=0).chat("s", [], []) is None


def test_D05_chain_returns_an_annotated_copy() -> None:
    """The chain never mutates a provider's result object (scripted defaults stay reusable)."""
    original = LLMResult(text="hi", latency_s=0.42)
    res = ask(LLMChain(ScriptedLLM(default=original), retries=0))
    assert res is not None and res is not original
    assert (original.route, original.latency_s) == ("", 0.42)
    assert res.provider_latency_s == 0.42 and res.route == "primary"


def test_FR12_chain_without_provider_returns_none() -> None:
    """No provider at all: ``chat`` returns None without raising."""
    chain = LLMChain(None)
    assert ask(chain) is None and chain.last_route == "none (no provider)" and not chain.available


# ------------------------------------------------------------------------------------------------------ builders
def test_D24_build_chain_with_both_keys() -> None:
    """Both keys: Gemini (Gemini API backend) primary, Sarvam hedged fallback, deadline = slower leg + margin."""
    chain = build_chain(llm_settings(), env={"GEMINI_API_KEY": FAKE_KEY, "SARVAM_API_KEY": FAKE_KEY})
    assert isinstance(chain.primary, GeminiLLM) and chain.primary.backend == "ai_studio"
    assert isinstance(chain.fallback, SarvamLLM)
    assert chain.hedging and chain.hedge_after_s == 1.2
    assert chain.deadline_s == pytest.approx(max(3.0, 1.2 + 2.5) + llm.DEADLINE_MARGIN_S)


def test_D24_build_chain_promotes_sarvam_without_gemini_key(caplog: pytest.LogCaptureFixture) -> None:
    """No Gemini key: Sarvam becomes the primary, hedging is off, and a warning names the missing key."""
    chain = build_chain(llm_settings(), env={"SARVAM_API_KEY": FAKE_KEY})
    assert isinstance(chain.primary, SarvamLLM) and chain.fallback is None and not chain.hedging
    assert "GEMINI_API_KEY is not set" in caplog.text and "promoted" in caplog.text
    assert FAKE_KEY not in caplog.text


def test_FR12_build_chain_without_any_key_returns_none_on_chat() -> None:
    """No keys at all: the chain exists and answers None (the engine's scripted safe reply takes over)."""
    chain = build_chain(llm_settings(), env={})
    assert chain.primary is None and ask(chain) is None


def test_D24_build_chain_uses_vertex_when_a_project_is_set() -> None:
    """``auto`` + a project: Gemini goes through Vertex AI (no API key needed)."""
    s = llm_settings(vertex=VertexSettings(project="demo-proj", location="global"))
    chain = build_chain(s, env={"SARVAM_API_KEY": FAKE_KEY}, token_provider=lambda: "fake-token")
    assert isinstance(chain.primary, GeminiLLM) and chain.primary.backend == "vertex"
    assert chain.primary.url.startswith("https://aiplatform.googleapis.com/v1/projects/demo-proj/")
    assert chain.hedging


def test_D24_forced_vertex_without_project_skips_gemini() -> None:
    """``gemini_backend: vertex`` with no project cannot build a URL: Gemini is skipped and Sarvam promoted."""
    chain = build_chain(llm_settings(gemini_backend="vertex"), env={"GEMINI_API_KEY": FAKE_KEY,
                                                                    "SARVAM_API_KEY": FAKE_KEY})
    assert isinstance(chain.primary, SarvamLLM) and chain.fallback is None


def test_D24_build_chain_makes_no_network_call() -> None:
    """Building chains (both backends) sends nothing and asks for no token."""
    rec = Recorder(httpx.Response(500))
    calls: list[str] = []

    def token() -> str:
        """Record any token request.

        Returns:
            A fake token.
        """
        calls.append("token")
        return "fake-token"

    build_chain(llm_settings(), env={"GEMINI_API_KEY": FAKE_KEY, "SARVAM_API_KEY": FAKE_KEY}, transport=rec.transport)
    build_chain(llm_settings(vertex=VertexSettings(project="demo-proj")), env={"SARVAM_API_KEY": FAKE_KEY},
                transport=rec.transport, token_provider=token)
    assert rec.requests == [] and calls == []


def test_D24_build_chain_reads_the_process_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no ``env`` argument the builder checks ``os.environ`` (names only)."""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("SARVAM_API_KEY", FAKE_KEY)
    assert isinstance(build_chain(llm_settings()).primary, SarvamLLM)
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    assert isinstance(build_chain(llm_settings()).primary, GeminiLLM)


def test_D18_build_judge_uses_judge_settings() -> None:
    """The judge is the configured Gemini model at its own thinking level, or None when it cannot run."""
    judge = build_judge(llm_settings(), env={"GEMINI_API_KEY": FAKE_KEY})
    assert isinstance(judge, GeminiLLM) and judge.ref.thinking_level == "medium" and judge.max_tokens == 2048
    assert build_judge(llm_settings(), env={}) is None
    assert build_judge(llm_settings(judge=SARVAM), env={"SARVAM_API_KEY": FAKE_KEY}) is None


def test_D24_chain_plan_matches_build_chain() -> None:
    """The preflight plan describes exactly what the builder builds."""
    env = {"SARVAM_API_KEY": FAKE_KEY}
    plan = chain_plan(llm_settings(), env)
    chain = build_chain(llm_settings(), env=env)
    assert plan["effective"]["primary"] == chain.primary.ref.model
    assert plan["effective"]["fallback"] is None and plan["effective"]["hedge_after_s"] is None
    assert plan["configured"]["primary"]["unavailable_reason"].startswith("GEMINI_API_KEY")
    assert FAKE_KEY not in json.dumps(plan)


# ------------------------------------------------------------------------------------------------- error helpers
def test_D24_error_info_reads_retry_delay_and_free_tier_quota() -> None:
    """A free-tier 429 names its quota; RetryInfo gives the delay; a per-day quota id is recognised."""
    resp = google_error(429, "RESOURCE_EXHAUSTED", retry="41.5s",
                        metric="generativelanguage.googleapis.com/generate_content_free_tier_requests",
                        quota_id="GenerateRequestsPerDayPerProjectPerModel-FreeTier")
    info = error_info(httpx.HTTPStatusError("429", request=resp.request, response=resp))
    assert (info.status_code, info.status, info.retry_after_s) == (429, "RESOURCE_EXHAUSTED", 41.5)
    assert info.free_tier and info.daily_quota and info.retryable
    assert info.describe().startswith("HTTP 429 RESOURCE_EXHAUSTED: ")


def test_D24_error_info_redacts_key_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """If an error body ever echoed a key, the parsed reason would not contain it."""
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    resp = httpx.Response(400, text=f"bad key {FAKE_KEY}", request=httpx.Request("POST", "https://x.test"))
    info = error_info(httpx.HTTPStatusError("400", request=resp.request, response=resp))
    assert FAKE_KEY not in info.reason and "[redacted]" in info.reason


def _raiser(*responses: httpx.Response) -> Callable[[], str]:
    """A callable that raises an HTTPStatusError per queued response, then returns ``"ok"``.

    Args:
        *responses: Error responses to raise in order.

    Returns:
        The callable.
    """
    queue = list(responses)

    def fn() -> str:
        """Raise the next queued error or succeed.

        Returns:
            ``"ok"`` once the queue is empty.
        """
        if queue:
            r = queue.pop(0)
            raise httpx.HTTPStatusError(str(r.status_code), request=r.request, response=r)
        return "ok"

    return fn


def test_D24_call_with_retries_honours_retry_info() -> None:
    """A per-minute 429 with RetryInfo 2 s: wait exactly that long, then succeed."""
    slept: list[float] = []
    fn = _raiser(google_error(429, "RESOURCE_EXHAUSTED", retry="2s", quota_id="RequestsPerMinutePerProject"))
    assert call_with_retries(fn, sleep=slept.append) == "ok" and slept == [2.0]


def test_D24_call_with_retries_stops_on_long_delay_or_daily_quota() -> None:
    """A delay above the limit, or an exhausted daily quota, stops at once without sleeping."""
    slept: list[float] = []
    with pytest.raises(RateLimitedError, match="wait 120 s"):
        call_with_retries(_raiser(google_error(429, "RESOURCE_EXHAUSTED", retry="120s")), sleep=slept.append)
    with pytest.raises(RateLimitedError, match="daily quota"):
        call_with_retries(_raiser(google_error(429, "RESOURCE_EXHAUSTED", retry="10s",
                                               quota_id="GenerateRequestsPerDayPerProjectPerModel-FreeTier")),
                          sleep=slept.append)
    assert slept == []


def test_D24_call_with_retries_backs_off_then_gives_up() -> None:
    """503 without RetryInfo: exponential back-off (2 s, 4 s) and the last error after three attempts."""
    slept: list[float] = []
    errs = [google_error(503, "UNAVAILABLE") for _ in range(3)]
    with pytest.raises(httpx.HTTPStatusError):
        call_with_retries(_raiser(*errs), sleep=slept.append)
    assert slept == [2.0, 4.0]


def test_D24_call_with_retries_does_not_retry_client_errors() -> None:
    """A 400 (bad request) is not transient: raised at once."""
    slept: list[float] = []
    with pytest.raises(httpx.HTTPStatusError):
        call_with_retries(_raiser(google_error(400, "INVALID_ARGUMENT")), sleep=slept.append)
    assert slept == []
