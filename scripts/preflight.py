#!/usr/bin/env python3
"""Pre-demo checks: key names present (never values), workbook loads, tests' fixture present, providers reachable.

Usage: ``python scripts/preflight.py [--online]``. ``--online`` makes one tiny call to Sarvam (chat) to confirm
the key works and credit remains. REQ: compliance (secrets), DL-A.
"""

from __future__ import annotations

import argparse
import os
import sys

import httpx

from telecaller.config import ROOT, key_status, load_settings
from telecaller.data.loader import load_workbook


def main() -> int:
    """Run the checks and print one line per check.

    Returns:
        Exit code 0 when every required check passes.
    """
    ap = argparse.ArgumentParser()
    ap.add_argument("--online", action="store_true", help="make one tiny Sarvam call")
    args = ap.parse_args()
    s = load_settings()
    ok = True
    keys = key_status(["SARVAM_API_KEY", "GEMINI_API_KEY", "HF_TOKEN", "AZURE_SPEECH_KEY", "ANTHROPIC_API_KEY"])
    for name, present in keys.items():
        required = name == "SARVAM_API_KEY"
        print(f"{'OK ' if present else ('ERR' if required else '-- ')} {name}: {'set' if present else 'not set'}"
              f"{' (required)' if required else ' (optional)'}")
        ok &= present or not required
    ds = load_workbook(s.paths.resolve(s.paths.workbook))
    print(f"OK  workbook: {len(ds.retailers)} retailers, {len(ds.products)} SKUs, {len(ds.purchases)} history rows")
    fixture = ROOT / "tests" / "fixtures" / "golden_business_logic.json"
    print(f"{'OK ' if fixture.exists() else 'ERR'} golden fixture: {fixture.relative_to(ROOT)}")
    ok &= fixture.exists()
    if args.online and keys["SARVAM_API_KEY"]:
        try:
            r = httpx.post("https://api.sarvam.ai/v1/chat/completions", timeout=10,
                           headers={"api-subscription-key": os.environ["SARVAM_API_KEY"]},
                           json={"model": s.llm.primary.model, "max_tokens": 5,
                                 "messages": [{"role": "user", "content": "Say OK"}]})
            print(f"{'OK ' if r.status_code == 200 else 'ERR'} Sarvam chat: HTTP {r.status_code}")
            ok &= r.status_code == 200
        except httpx.HTTPError as exc:
            print(f"ERR Sarvam chat: {type(exc).__name__}")
            ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
