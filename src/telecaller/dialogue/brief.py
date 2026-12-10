"""Pre-call brief: the strongest Gemini model reviews the code's picks before a call and writes the talking points.

What this module owns:

* ``BriefService.request`` starts one background request per retailer (deduplicated, cached for a few hours) as soon
  as a call or a message thread starts, so the brief is usually ready by the time identity is verified.
* ``CallBrief``: the validated result (a headline, which of the code's suggestions to lead with and why, short
  talking points, likely objections with grounded answers, things to avoid), plus ``prompt_block`` that renders it
  for the fast model's system prompt and ``as_dict`` for the console.

What it must never do: change the cart, invent a product, or block a turn. The code still decides products, stock and
quantities (``domain/recommender.py``); the brief only advises how to talk about them.

Decision: the strongest model writes an advisory brief once per call over the strongest model answering every turn,
because a Pro-class reply takes about 3-8 s (measured 3.6-4.7 s for a one-line JSON answer with low thinking) and the
voice call must answer within about 1 s; the fast model (Gemini Flash) keeps the live turns and reads the brief.

Decision: grounding by validation over trusting the model: the lead suggestion must be one of the code's candidates,
and any sentence carrying a number that is not in the facts is dropped, so the brief cannot introduce a price,
quantity or date the data does not support.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

log = logging.getLogger(__name__)

#: Default brief model: the strongest Gemini text model the project's key lists (Pro class, explicit version
#: ``3.1-pro-preview-01-2026``). Decision: a pinned model id over the ``gemini-pro-latest`` alias, because an alias
#: can move to a new model between rehearsal and demo.
BRIEF_MODEL_DEFAULT = "gemini-3.1-pro-preview"

#: Environment variable that overrides the model; ``off`` disables briefs (tests, offline runs).
ENV_MODEL = "LLM_BRIEF_MODEL"

#: Thinking level for the brief. Decision: ``medium`` over ``high``, because the brief must usually be ready within
#: the ~10-15 s of opening and identity check, and the task is a short review of pre-computed facts.
BRIEF_THINKING = "medium"

#: Per-request timeout (seconds); a slow brief is simply not used for this call.
BRIEF_TIMEOUT_S = 60.0

#: Reply budget for the JSON brief (the thinking allowance is added on top by the client).
BRIEF_MAX_TOKENS = 1200

#: How long a ready brief is reused for the same retailer (seconds): the data changes once a day in this prototype.
BRIEF_TTL_S = 6 * 3600

#: Caps that keep the brief short enough for the fast model's prompt.
MAX_POINTS, MAX_OBJECTIONS, MAX_AVOID, MAX_TEXT = 4, 3, 3, 220

_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")

#: JSON schema the model must follow (OpenAPI subset accepted by Gemini's ``responseSchema``).
BRIEF_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "headline": {"type": "string", "description": "One sentence: why this call matters today."},
        "lead_sku_id": {"type": "string", "description": "One sku_id from candidates to lead with, or empty."},
        "lead_reason": {"type": "string", "description": "Why lead with it, from the facts, one sentence."},
        "talking_points": {"type": "array", "items": {"type": "string"}},
        "objections": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"objection": {"type": "string"}, "answer": {"type": "string"}},
                "required": ["objection", "answer"],
            },
        },
        "avoid": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["headline", "lead_sku_id", "lead_reason", "talking_points", "objections", "avoid"],
}

SYSTEM = (
    "You are a senior Marico sales manager preparing a colleague, an AI telecaller, for a short call to a kirana "
    "retailer. You receive facts computed from the retailer's purchase history and the stock at their distributor, "
    "and the candidate suggestions the system already chose (product, quantity, and the reason code). Review them "
    "and write a brief: a one-sentence headline; which ONE candidate to lead with (its sku_id, or empty if none fits) "
    "and why; up to 4 short talking points; up to 3 likely objections, each with a short honest answer; up to 3 "
    "things to avoid. Rules: use ONLY the facts given; never invent prices, discounts, schemes, credit, delivery "
    "dates or products; quote numbers exactly as given; keep each sentence under 25 words; plain English; no "
    "pressure tactics, fake urgency or flattery."
)


def _now_iso() -> str:
    """Current UTC time as an ISO string.

    Returns:
        The timestamp, seconds precision.
    """
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class CallBrief:
    """A validated pre-call brief (advisory only; it never changes the cart).

    Attributes:
        retailer_id: The retailer the brief is for.
        status: ``pending`` (request running), ``ready``, ``failed`` or ``off`` (disabled or no credentials).
        model: Model id that wrote it.
        headline: Why the call matters today.
        lead_sku_id: One of the code's candidate SKUs to lead with, or None.
        lead_reason: Why to lead with it.
        talking_points: Short points, grounded in the facts.
        objections: ``[{"objection", "answer"}]`` pairs.
        avoid: Things not to do on this call.
        latency_s: Model latency when ready.
        error: Short error label when failed.
        created_at: When the request started (UTC ISO).
    """

    retailer_id: str
    status: Literal["pending", "ready", "failed", "off"]
    model: str
    headline: str = ""
    lead_sku_id: str | None = None
    lead_reason: str = ""
    talking_points: list[str] = field(default_factory=list)
    objections: list[dict[str, str]] = field(default_factory=list)
    avoid: list[str] = field(default_factory=list)
    latency_s: float | None = None
    error: str | None = None
    created_at: str = field(default_factory=_now_iso)

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready copy for the console and call logs.

        Returns:
            A plain dict.
        """
        return asdict(self)

    def prompt_block(self) -> str:
        """Render a ready brief for the fast model's system prompt (empty when not ready).

        Returns:
            A few lines headed "Pre-call brief", or "".
        """
        if self.status != "ready":
            return ""
        lines = ["Pre-call brief (advice from a sales manager; the facts above still win):"]
        if self.headline:
            lines.append(f"- Today: {self.headline}")
        if self.lead_sku_id:
            lines.append(f"- Lead with {self.lead_sku_id}: {self.lead_reason}")
        lines += [f"- {p}" for p in self.talking_points]
        lines += [f"- If they say \"{o['objection']}\": {o['answer']}" for o in self.objections]
        lines += [f"- Avoid: {a}" for a in self.avoid]
        return "\n".join(lines)


def _numbers(text: str) -> set[str]:
    """Numbers that occur in a text, normalised (commas removed).

    Args:
        text: Any text.

    Returns:
        The set of number strings.
    """
    return {n.replace(",", "") for n in _NUMBER.findall(text)}


def _clean(text: Any, allowed_numbers: set[str]) -> str:
    """Trim a model sentence and drop it when it carries a number that is not in the facts.

    Args:
        text: The model's string (anything else counts as empty).
        allowed_numbers: Numbers present in the facts.

    Returns:
        The cleaned sentence, or "" when it must not be used.
    """
    if not isinstance(text, str):
        return ""
    out = " ".join(text.split())[:MAX_TEXT]
    if not out or not _numbers(out) <= allowed_numbers:
        return ""
    return out


def validate_brief(retailer_id: str, model: str, data: Mapping[str, Any], facts: Mapping[str, Any],
                   allowed_skus: Iterable[str], latency_s: float | None = None) -> CallBrief:
    """Turn the model's JSON into a grounded ``CallBrief``.

    Business rules: the lead SKU must be one of the code's candidates (else None); every sentence with a number not
    present in the facts is dropped; lists are capped so the fast model's prompt stays small.

    Args:
        retailer_id: Retailer the brief is for.
        model: Model id.
        data: Parsed JSON from the model.
        facts: The facts that were sent (numbers allowed in the brief come from here).
        allowed_skus: The code's candidate SKU ids.
        latency_s: Model latency.

    Returns:
        A ``ready`` brief (possibly with empty parts).
    """
    allowed_numbers = _numbers(json.dumps(facts, ensure_ascii=False, default=str))
    skus = set(allowed_skus)
    lead = data.get("lead_sku_id") if isinstance(data.get("lead_sku_id"), str) else ""
    lead = lead.strip().upper() or None
    if lead not in skus:
        lead = None
    points = [p for p in (_clean(x, allowed_numbers) for x in data.get("talking_points") or []) if p][:MAX_POINTS]
    objections = []
    for item in data.get("objections") or []:
        if not isinstance(item, Mapping):
            continue
        obj, ans = _clean(item.get("objection"), allowed_numbers), _clean(item.get("answer"), allowed_numbers)
        if obj and ans:
            objections.append({"objection": obj, "answer": ans})
    avoid = [a for a in (_clean(x, allowed_numbers) for x in data.get("avoid") or []) if a][:MAX_AVOID]
    return CallBrief(retailer_id=retailer_id, status="ready", model=model,
                     headline=_clean(data.get("headline"), allowed_numbers),
                     lead_sku_id=lead, lead_reason=_clean(data.get("lead_reason"), allowed_numbers) if lead else "",
                     talking_points=points, objections=objections[:MAX_OBJECTIONS], avoid=avoid,
                     latency_s=latency_s)


def brief_model(env: Mapping[str, str] | None = None) -> str | None:
    """The configured brief model, or None when briefs are disabled.

    Args:
        env: Environment mapping (default ``os.environ``).

    Returns:
        The model id, or None for ``off``.
    """
    env = os.environ if env is None else env
    value = (env.get(ENV_MODEL) or BRIEF_MODEL_DEFAULT).strip()
    return None if value.lower() in {"off", "none", "0", ""} else value


def default_client_factory(model: str) -> Any:
    """Build the Gemini JSON client for the brief from the app settings (no network call).

    Args:
        model: Model id.

    Returns:
        A client with ``generate_json``, or None when credentials are missing.
    """
    from telecaller.config import ModelRef, load_settings
    from telecaller.providers.llm import build_judge

    ref = ModelRef(provider="gemini", model=model, timeout_s=BRIEF_TIMEOUT_S, thinking_level=BRIEF_THINKING)
    return build_judge(load_settings().llm, ref=ref, max_tokens=BRIEF_MAX_TOKENS)


class BriefService:
    """Background brief requests with a per-retailer cache (thread-safe; never blocks a turn)."""

    def __init__(self, client_factory: Callable[[str], Any] | None = None, *, model: str | None = None,
                 env: Mapping[str, str] | None = None, max_workers: int = 2, ttl_s: float = BRIEF_TTL_S) -> None:
        """Configure the service (the client is built lazily on the first request).

        Args:
            client_factory: ``model -> client`` with ``generate_json(system, prompt, response_schema=...)``.
            model: Model override (default from ``LLM_BRIEF_MODEL`` or ``BRIEF_MODEL_DEFAULT``).
            env: Environment mapping for the model lookup.
            max_workers: Concurrent brief requests. Decision: 2, because at most 3 calls run at once and a queued
                brief is still useful a few seconds later.
            ttl_s: Cache lifetime of a ready brief.
        """
        self.model = model if model is not None else brief_model(env)
        self._factory = client_factory or default_client_factory
        self._client: Any = None
        self._client_failed = False
        self._ttl = ttl_s
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, CallBrief]] = {}
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="call-brief")

    @property
    def enabled(self) -> bool:
        """Whether briefs are configured (a model is set and its client could be built).

        Returns:
            True when requests will be sent.
        """
        return bool(self.model) and not self._client_failed

    def _get_client(self) -> Any:
        """Build the client once; remember a failure so later calls skip quickly.

        Returns:
            The client, or None.
        """
        if self._client is None and not self._client_failed and self.model:
            try:
                self._client = self._factory(self.model)
            except Exception as exc:  # noqa: BLE001 - a missing key must never break a call
                log.warning("brief client unavailable: %s", type(exc).__name__)
                self._client = None
            if self._client is None:
                self._client_failed = True
        return self._client

    def get(self, retailer_id: str) -> CallBrief | None:
        """The current brief for a retailer (pending, ready or failed), if any and not expired.

        Args:
            retailer_id: Retailer id.

        Returns:
            The brief or None.
        """
        with self._lock:
            hit = self._cache.get(retailer_id)
        if hit is None or time.monotonic() - hit[0] > self._ttl:
            return None
        return hit[1]

    def request(self, retailer_id: str, facts: Mapping[str, Any], allowed_skus: Iterable[str]) -> CallBrief:
        """Start a brief in the background unless a fresh one exists or is running.

        Args:
            retailer_id: Retailer id.
            facts: JSON-ready facts (profile, history, due SKUs, candidates with reasons, stock, prices).
            allowed_skus: SKU ids the brief may lead with (the code's candidates).

        Returns:
            The cached or new (``pending``) brief; ``off`` when disabled.
        """
        current = self.get(retailer_id)
        if current is not None and current.status in {"pending", "ready"}:
            return current
        if not self.model:
            return CallBrief(retailer_id=retailer_id, status="off", model="")
        brief = CallBrief(retailer_id=retailer_id, status="pending", model=self.model)
        with self._lock:
            self._cache[retailer_id] = (time.monotonic(), brief)
        skus = list(allowed_skus)
        facts_copy = json.loads(json.dumps(facts, ensure_ascii=False, default=str))
        self._pool.submit(self._run, retailer_id, facts_copy, skus)
        return brief

    def _run(self, retailer_id: str, facts: dict[str, Any], skus: list[str]) -> None:
        """Worker: ask the model, validate, store (failures are logged and stored as ``failed``).

        Args:
            retailer_id: Retailer id.
            facts: The facts to send.
            skus: Allowed lead SKUs.
        """
        client = self._get_client()
        if client is None:
            result = CallBrief(retailer_id=retailer_id, status="off", model=self.model or "")
        else:
            prompt = "Facts (JSON):\n" + json.dumps(facts, ensure_ascii=False, indent=None)
            started = time.monotonic()
            try:
                answer = client.generate_json(SYSTEM, prompt, response_schema=BRIEF_SCHEMA)
                data = getattr(answer, "data", answer)
                latency = getattr(answer, "latency_s", time.monotonic() - started)
                result = validate_brief(retailer_id, self.model or "", data if isinstance(data, Mapping) else {},
                                        facts, skus, latency_s=round(float(latency), 2))
                log.info("brief for %s ready in %.1f s", retailer_id, latency)
            except Exception as exc:  # noqa: BLE001 - the call goes on without a brief
                log.warning("brief for %s failed: %s", retailer_id, type(exc).__name__)
                result = CallBrief(retailer_id=retailer_id, status="failed", model=self.model or "",
                                   error=type(exc).__name__)
        with self._lock:
            self._cache[retailer_id] = (time.monotonic(), result)

    def wait(self, retailer_id: str, timeout_s: float = 30.0) -> CallBrief | None:
        """Block until a retailer's brief is no longer pending (tests, evaluation and the console prefetch).

        Args:
            retailer_id: Retailer id.
            timeout_s: Maximum wait.

        Returns:
            The brief (possibly still pending at timeout) or None.
        """
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            brief = self.get(retailer_id)
            if brief is None or brief.status != "pending":
                return brief
            time.sleep(0.05)
        return self.get(retailer_id)
