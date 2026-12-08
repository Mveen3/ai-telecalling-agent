"""Build ``ui/assets/mock-data.js``: the data behind the pages' ``?mock=1`` preview mode.

What this script owns: replaying scripted retailer lines through the real dialogue engine (rules path, no LLM) on a
throw-away copy of the demo database, and writing the resulting call snapshots, call plan, orders, records,
escalations and call logs as one ES module for ``ui/assets/mock.js``.
What it must never do: touch the real demo database, call a network LLM, or read secrets (it sets
``TELECALLER_DISABLE_LLM=1`` and builds the engine with ``llm=None``).

Run from the repository root: ``.venv/bin/python src/telecaller/ui/tools/build_mock_data.py``.

Decision: recorded engine output over hand-written fixtures, because the preview then shows the agent's real
wording, cart maths and order JSON shape, and regenerating after an engine change keeps it truthful.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

os.environ["TELECALLER_DISABLE_LLM"] = "1"
ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "src"))

from telecaller.config import load_settings  # noqa: E402
from telecaller.data.repository import SQLiteRepository  # noqa: E402
from telecaller.dialogue.engine import DialogueEngine  # noqa: E402
from telecaller.dialogue.snapshot import call_snapshot  # noqa: E402
from telecaller.domain.planner import plan_window  # noqa: E402

OUT = ROOT / "src" / "telecaller" / "ui" / "assets" / "mock-data.js"

# Scripted calls whose snapshots the preview replays (retailer ID, retailer lines, voice, retailer language).
SCRIPTED: dict[str, tuple[str, list[str], str, str]] = {
    "order": ("R059", ["haan ji", "haan boliye", "Parachute 500 ml ke 10 bhej do", "haan, 200 ml wala", "das",
                       "Livon serum 50 ml ke 10", "10 nahi, 15 kar do", "bas", "nahi", "nahi", "haan"], "sanchita",
              "hi-IN"),
    "complaint": ("R047", ["haan ji", "haan", "pichhli baar ka order galat aaya, kam aaya", "nariyal tel wala",
                           "sirf 3 mile", "nahi"], "aditya", "hi-IN"),
    "callback": ("R064", ["haan ji", "haan", "aaj order nahi karna", "haan, kal shaam 6 baje call karna"], "sanchita",
                 "hi-IN"),
    "tamil": ("R050", ["ஆமா", "சரி", "Parachute 500 ml பத்து pieces வேணும்", "போதும்", "வேண்டாம்", "வேண்டாம்", "ஆமா"],
              "aditya", "ta-IN"),
}
# Extra short calls that give the Insights preview a realistic spread of outcomes.
EXTRA: list[tuple[str, list[str]]] = [
    ("R023", ["haan ji", "mujhe call mat karna, mera number hata do"]),
    ("R010", ["nahi, yeh galat number hai"]),
    ("R030", ["haan ji", "abhi busy hoon, baad mein call karo", "kal subah 11 baje"]),
]
# Decision: run voice calls on the "voice_webrtc" channel and relabel them "voice_ws" in the output, because the
# Order model's channel field does not list "voice_ws" yet; the relabel keeps the preview consistent with the
# hosted (WebSocket) demo. Drop the relabel once the model accepts "voice_ws".
RUN_CHANNEL = "voice_webrtc"
SHOWN_CHANNEL = "voice_ws"


def run_call(eng: DialogueEngine, repo: SQLiteRepository, rid: str, lines: list[str], voice: str,
             lang: str) -> list[dict[str, Any]]:
    """Run one scripted call through the engine and return its snapshots.

    Args:
        eng: Dialogue engine (no LLM).
        repo: Repository on the throw-away database.
        rid: Retailer ID.
        lines: Retailer lines, in order.
        voice: Voice preset ID.
        lang: Language code recorded for the retailer's lines.

    Returns:
        ``call.started`` followed by one ``call.turn`` snapshot per handled line.
    """
    sess, reply = eng.start(rid, channel=RUN_CHANNEL, voice=voice)
    snaps = [call_snapshot(repo, sess, reply, kind="call.started")]
    for line in lines:
        if sess.ended:
            break
        r = eng.handle(sess, line)
        snaps.append(call_snapshot(repo, sess, r, kind="call.turn", user_text=line, user_language=lang))
    return snaps


def sample_lines() -> list[tuple[str, list[str]]]:
    """Retailer lines of the committed sample transcripts (``outputs/samples/*.md``), if present.

    Returns:
        ``[(retailer_id, lines)]``.
    """
    out = []
    for md in sorted((ROOT / "outputs" / "samples").glob("*.md")):
        m = re.search(r"_R(\d{3})", md.name)
        if m:
            lines = [ln.split("**Retailer**: ", 1)[1].strip() for ln in md.read_text(encoding="utf-8").splitlines()
                     if ln.startswith("**Retailer**: ")]
            out.append(("R" + m.group(1), lines))
    return out


def build() -> dict[str, Any]:
    """Build the mock dataset on a temporary database.

    Returns:
        The dict written to ``mock-data.js``.
    """
    s = load_settings()
    with tempfile.TemporaryDirectory() as tmp:
        repo = SQLiteRepository(Path(tmp) / "mock.sqlite", s.paths.resolve(s.paths.workbook), reseed=True)
        eng = DialogueEngine(repo, s, llm=None)
        # The plan is computed before any call, as the console sees it at the start of the day.
        windows = sorted({repo.preference(r.retailer_id).preferred_calling_window for r in repo.retailers()})
        plan: dict[str, Any] = {}
        for w in windows:
            p = plan_window(repo, w, s.business)
            for row in p["plan"]:
                r = repo.retailer(row["retailer"])
                row.update({"name": r.retailer_name, "city": r.city, "language": r.preferred_language})
            plan[w] = p
        calls = {name: run_call(eng, repo, rid, lines, voice, lang)
                 for name, (rid, lines, voice, lang) in SCRIPTED.items()}
        for rid, lines in sample_lines() + EXTRA:
            try:
                run_call(eng, repo, rid, lines, "sanchita", "hi-IN")
            except Exception as exc:  # noqa: BLE001 - a sample that no longer replays should not stop the build
                print(f"skipped {rid}: {exc}")
        try:
            from telecaller.web.routes import LANGUAGE_CODES  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - the web package is optional for this script
            LANGUAGE_CODES = {}
        retailers = [{"retailer_id": r.retailer_id, "name": r.retailer_name, "city": r.city, "state": r.state,
                      "language": r.preferred_language,
                      "language_code": LANGUAGE_CODES.get(r.preferred_language, "hi-IN"),
                      "do_not_call": repo.is_do_not_call(r.retailer_id), "segment": r.retailer_segment}
                     for r in repo.retailers()]
        voices = [{"id": vid, "label": p.label, "gender": p.gender, "agent_name": p.agent_name}
                  for vid, p in s.tts.voices.items()]
        escalations = repo.records("Escalation")
        for e in escalations:
            e["overdue"] = False
        logs = list(reversed(repo.records("CallLog")))
        for c in logs:
            c.pop("turns", None)  # transcripts are not needed for the preview and would triple the file size
        return {
            "config": {"voices": voices, "default_voice": s.tts.default_voice, "languages": dict(LANGUAGE_CODES),
                       "demo_clock": s.demo_clock.isoformat(), "as_of": s.as_of_date.isoformat(),
                       "ring_timeout_s": s.web.ring_timeout_s, "auth_required": True},
            "retailers": retailers,
            "plan": {"as_of": s.as_of_date.isoformat(), "windows": plan},
            "calls": calls,
            "orders": repo.orders(None),
            "records": list(reversed([r for r in repo.records(None) if r["_kind"] != "CallLog"])),
            "escalations": escalations,
            "call_logs": logs,
        }


def main() -> None:
    """Write ``mock-data.js`` and print a one-line summary."""
    data = build()
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
    text = text.replace(f'"channel":"{RUN_CHANNEL}"', f'"channel":"{SHOWN_CHANNEL}"')
    header = (
        "/**\n"
        " * Mock-mode data (?mock=1): synthetic dataset rows and scripted calls produced by the real dialogue engine\n"
        " * (rules path, no LLM) on a throw-away copy of the demo database. Used only by mock.js so every page can be\n"
        " * reviewed without a backend. Generated by src/telecaller/ui/tools/build_mock_data.py; never edit by hand.\n"
        " *\n"
        " * Decision: recorded engine output over hand-written fixtures, because the preview then shows the agent's\n"
        " * real wording, cart maths and order JSON shape instead of an imitation that could drift from the engine.\n"
        " */\n"
    )
    OUT.write_text(header + "export const MOCK_DATA = " + text + ";\n", encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)}: {len(text)} bytes, {len(data['call_logs'])} calls, "
          f"{len(data['orders'])} orders, {len(data['records'])} records")


if __name__ == "__main__":
    main()
