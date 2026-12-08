#!/usr/bin/env python3
"""Pre-demo checks: keys (names only, never values), data, the LLM plan, the voices and, optionally, live providers.

Usage::

    python scripts/preflight.py            # offline: keys, workbook, golden fixture, LLM plan, voice presets
    python scripts/preflight.py --online   # plus one tiny Sarvam chat call and one tiny Gemini call

What it reports:
* which keys are present (by name), and which ones each feature needs (speech: SARVAM_API_KEY; main LLM and Assamese
  voice: GEMINI_API_KEY or Vertex AI; hosted console: CONSOLE_PASSCODE);
* the LLM chain that would be built right now (primary, hedged fallback, backend, Vertex location, judge), from
  ``providers.llm.chain_plan`` without any network call;
* the voice presets (persona per language) and whether Assamese can be spoken;
* with ``--online``: "works" or the HTTP status and reason for Sarvam and Gemini. A Gemini 429 whose quota metric
  mentions the free tier gets an explicit hint, because a key from a project without billing allows only about 20
  requests per model per day, which ends a demo mid-call.
REQ: compliance (secrets never printed), DL-A.
"""

from __future__ import annotations

import argparse
import os
import sys

import httpx

from telecaller.config import ROOT, key_status, load_settings
from telecaller.data.loader import load_workbook
from telecaller.providers.llm import chain_plan, gemini_endpoint, resolve_gemini_backend


def line(status: str, text: str) -> None:
    """Print one check line with a fixed-width status tag.

    Args:
        status: ``OK``, ``ERR`` or ``--`` (optional and absent).
        text: The message.
    """
    print(f"{status:<3} {text}")


def gemini_online_check(model: str) -> bool:
    """One tiny Gemini API call through the AI Studio endpoint; explains free-tier quota errors.

    Args:
        model: Gemini model id.

    Returns:
        True when the call returned HTTP 200.
    """
    url = gemini_endpoint(model, backend="ai_studio")
    body = {"contents": [{"role": "user", "parts": [{"text": "Reply with one word: OK"}]}],
            "generationConfig": {"maxOutputTokens": 20}}
    try:
        r = httpx.post(url, headers={"x-goog-api-key": os.environ.get("GEMINI_API_KEY", "")}, json=body, timeout=20)
    except httpx.HTTPError as exc:
        line("ERR", f"Gemini {model}: {type(exc).__name__}")
        return False
    if r.status_code == 200:
        line("OK", f"Gemini {model}: works")
        return True
    err = r.json().get("error", {}) if r.headers.get("content-type", "").startswith("application/json") else {}
    metrics = [v.get("quotaMetric", "") for d in err.get("details", []) for v in d.get("violations", [])]
    line("ERR", f"Gemini {model}: HTTP {r.status_code} {err.get('status', '')}")
    if any("free_tier" in m for m in metrics):
        line("", "  hint: this key's Google Cloud project is on the FREE tier (about 20 requests per model per day);"
                 " link billing in AI Studio or use a key from the billed project")
    return False


def main() -> int:
    """Run the checks and print one line per check.

    Returns:
        Exit code 0 when every required check passes.
    """
    ap = argparse.ArgumentParser(description="Pre-demo checks")
    ap.add_argument("--online", action="store_true", help="make one tiny Sarvam call and one tiny Gemini call")
    args = ap.parse_args()
    s = load_settings()
    ok = True

    # Keys: names only. Decision: report purpose next to each name, so a missing key says what will not work.
    needs = {"SARVAM_API_KEY": ("required", "speech-to-text, voices, LLM fallback"),
             "GEMINI_API_KEY": ("needed locally", "main LLM (Gemini API), Assamese voice, judge"),
             "CONSOLE_PASSCODE": ("needed when hosted", "Marico console sign-in"),
             "SESSION_SECRET": ("optional", "console cookie signing (random per process if empty)"),
             "GOOGLE_CLOUD_PROJECT": ("Cloud Run only", "Gemini through Vertex AI")}
    keys = key_status(list(needs))
    for name, present in keys.items():
        level, purpose = needs[name]
        line("OK" if present else ("ERR" if level == "required" else "--"),
             f"{name}: {'set' if present else 'not set'} ({level}: {purpose})")
        ok &= present or level != "required"

    ds = load_workbook(s.paths.resolve(s.paths.workbook))
    line("OK", f"workbook: {len(ds.retailers)} retailers, {len(ds.products)} SKUs, {len(ds.purchases)} history rows")
    fixture = ROOT / "tests" / "fixtures" / "golden_business_logic.json"
    line("OK" if fixture.exists() else "ERR", f"golden fixture: {fixture.relative_to(ROOT)}")
    ok &= fixture.exists()

    plan = chain_plan(s.llm)
    eff = plan["effective"]
    line("OK" if eff["primary"] else "ERR",
         f"LLM plan: primary {eff['primary']} via {plan['gemini_backend']}"
         f"{' (location ' + str(plan['vertex']['location']) + ')' if plan['gemini_backend'] == 'vertex' else ''}, "
         f"hedge after {eff['hedge_after_s']} s -> {eff['fallback']}")
    for w in plan["warnings"]:
        line("--", f"LLM plan warning: {w}")
    judge = plan.get("judge") or {}
    line("OK" if judge else "--", f"judge: {judge.get('model', 'unavailable')}")

    for vid, p in s.tts.voices.items():
        default = " (default)" if vid == s.tts.default_voice else ""
        line("OK", f"voice {vid}{default}: {p.speaker} ({p.gender}, agent name {p.agent_name}) on {s.tts.model}")
    assamese = keys["GEMINI_API_KEY"]
    assamese_text = (f"Gemini TTS {s.tts.gemini_tts_model}" if assamese
                     else "unavailable (needs GEMINI_API_KEY); Assamese turns are flagged for review")
    line("OK" if assamese else "--", f"Assamese voice: {assamese_text}")

    if args.online:
        if keys["SARVAM_API_KEY"]:
            try:
                r = httpx.post("https://api.sarvam.ai/v1/chat/completions", timeout=10,
                               headers={"api-subscription-key": os.environ["SARVAM_API_KEY"]},
                               json={"model": (s.llm.fallback.model if s.llm.fallback else "sarvam-105b-conversations"),
                                     "max_tokens": 5, "messages": [{"role": "user", "content": "Say OK"}]})
                line("OK" if r.status_code == 200 else "ERR", f"Sarvam chat: HTTP {r.status_code}")
                ok &= r.status_code == 200
            except httpx.HTTPError as exc:
                line("ERR", f"Sarvam chat: {type(exc).__name__}")
                ok = False
        if keys["GEMINI_API_KEY"] and resolve_gemini_backend(s.llm) == "ai_studio" and eff["primary"]:
            ok &= gemini_online_check(s.llm.primary.model)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
