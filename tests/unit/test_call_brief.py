"""Tests for the pre-call brief (dialogue/brief.py): grounding, caching, failure handling, prompt rendering."""

from __future__ import annotations

from types import SimpleNamespace

from telecaller.dialogue.brief import BriefService, CallBrief, brief_model, validate_brief

FACTS = {
    "retailer": {"id": "R004", "name": "Anand Traders", "city": "Indore"},
    "candidates": [
        {"sku_id": "P013", "product": "Livon Serum 50 ml", "suggested_qty": 23, "reason": "HISTORY_DUE",
         "last_qty": 18, "days_since": 38},
        {"sku_id": "P016", "product": "Nihar Naturals Coconut Oil 500 ml", "suggested_qty": 6,
         "reason": "HISTORY_DUE_OTHER_CATEGORY", "margin_inr": 37},
    ],
}


class FakeClient:
    """A stand-in for the Gemini JSON client that returns a fixed answer or raises."""

    def __init__(self, data=None, exc: Exception | None = None) -> None:
        """Store the canned answer.

        Args:
            data: JSON the fake model returns.
            exc: Exception to raise instead.
        """
        self.data, self.exc, self.calls = data, exc, 0

    def generate_json(self, system, prompt, response_schema=None):
        """Return the canned answer like ``GeminiLLM.generate_json``.

        Args:
            system: System instruction (unused).
            prompt: Prompt (unused).
            response_schema: Schema (unused).

        Returns:
            An object with ``data`` and ``latency_s``.
        """
        self.calls += 1
        if self.exc:
            raise self.exc
        return SimpleNamespace(data=self.data, latency_s=4.2)


def test_FR07_brief_lead_must_be_a_code_candidate_and_numbers_grounded():
    """A lead SKU outside the code's candidates is dropped, and sentences with invented numbers are removed.

    REQ: FR-07 (personalised recommendation), I7 (never invent prices or schemes).
    """
    data = {"headline": "Livon Serum is due: 18 bought 38 days ago.", "lead_sku_id": "P099",
            "lead_reason": "x", "talking_points": ["Margin on Nihar is 37 rupees.", "Offer a 10% discount."],
            "objections": [{"objection": "Too many", "answer": "Last time you took 18."},
                           {"objection": "Price", "answer": "MRP is 999."}],
            "avoid": ["Do not push after a no."]}
    brief = validate_brief("R004", "m", data, FACTS, ["P013", "P016"])
    assert brief.status == "ready"
    assert brief.lead_sku_id is None and brief.lead_reason == ""
    assert brief.headline.startswith("Livon Serum is due")
    assert brief.talking_points == ["Margin on Nihar is 37 rupees."]
    assert brief.objections == [{"objection": "Too many", "answer": "Last time you took 18."}]
    assert brief.avoid == ["Do not push after a no."]


def test_FR07_brief_service_runs_in_background_and_caches():
    """``request`` returns at once (pending), the worker stores a ready brief, and a second request reuses it.

    REQ: FR-07; latency budget (the brief never blocks a turn).
    """
    fake = FakeClient({"headline": "Due today.", "lead_sku_id": "p013", "lead_reason": "Bought 18, 38 days ago.",
                       "talking_points": [], "objections": [], "avoid": []})
    svc = BriefService(lambda model: fake, model="test-pro")
    first = svc.request("R004", FACTS, ["P013", "P016"])
    assert first.status in {"pending", "ready"}
    done = svc.wait("R004", 5)
    assert done is not None and done.status == "ready"
    assert done.lead_sku_id == "P013" and done.latency_s == 4.2
    again = svc.request("R004", FACTS, ["P013", "P016"])
    assert again is done and fake.calls == 1
    block = done.prompt_block()
    assert "Lead with P013" in block and block.startswith("Pre-call brief")


def test_FR07_brief_failure_is_recorded_and_never_raises():
    """A model error leaves a ``failed`` brief with an error label; the caller is never interrupted.

    REQ: E45 (provider failure degrades gracefully).
    """
    svc = BriefService(lambda model: FakeClient(exc=TimeoutError("slow")), model="test-pro")
    svc.request("R004", FACTS, ["P013"])
    done = svc.wait("R004", 5)
    assert done is not None and done.status == "failed" and done.error == "TimeoutError"
    assert done.prompt_block() == ""


def test_FR07_brief_disabled_by_env_or_missing_client():
    """``LLM_BRIEF_MODEL=off`` disables briefs; a factory returning None (no key) gives an ``off`` brief.

    REQ: offline runs need no keys.
    """
    assert brief_model({"LLM_BRIEF_MODEL": "off"}) is None
    assert brief_model({}) == "gemini-3.1-pro-preview"
    off = BriefService(model=None, env={"LLM_BRIEF_MODEL": "off"})
    assert off.request("R004", FACTS, ["P013"]).status == "off"
    nokey = BriefService(lambda model: None, model="test-pro")
    nokey.request("R004", FACTS, ["P013"])
    done = nokey.wait("R004", 5)
    assert done is not None and done.status == "off" and not nokey.enabled


def test_FR07_brief_as_dict_is_json_ready():
    """``as_dict`` returns plain data for the console snapshot.

    REQ: FC-11 (operations console visibility).
    """
    brief = CallBrief(retailer_id="R004", status="pending", model="m")
    out = brief.as_dict()
    assert out["status"] == "pending" and out["talking_points"] == []
