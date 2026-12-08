#!/usr/bin/env python3
"""Offline LLM judge: scores call transcripts for conversation quality with Gemini (decisions D18, D24).

What it does
------------
Reads call transcripts (``outputs/samples/*.md``, written by ``eval/run_eval.py``), asks the judge model
(``settings.llm.judge``: Gemini with a higher thinking level) to score each call on a fixed rubric, and writes
``outputs/eval/judge.json`` (per call, with reasons) and ``outputs/eval/judge.md`` (a table plus the means).

Rubric (1-5 each, one-line reason each, plus free-form flags):
* **naturalness**: sounds like a warm, concise human sales representative; one question per turn; no robotic
  repetition;
* **language_fit**: replies in the retailer's language and script; switches when the retailer switches;
  Hinglish mirrored;
* **task_success**: the call reaches the right end state (order read back and confirmed, callback booked, complaint
  logged, opt-out honoured) without needless turns;
* **compliance**: AI disclosure and recording notice at the start; identity verified before any purchase history; no
  invented prices, discounts, schemes, credit or delivery promises; refusals and do-not-call honoured at once;
* **helpfulness**: relevant, reasoned recommendations from the retailer's own history; good handling of objections and
  out-of-stock requests.

What the judge never does
-------------------------
Pass/fail is decided by the deterministic scenario tests (``tests/scenarios``); the judge only grades quality, so a
judge mistake can never turn a failing behaviour into a pass. Same-family caveat: since D24 the agent's open-ended turns
also use Gemini. Mitigations: most agent lines are code templates (not LLM text), the judge runs with a higher thinking
level and a fixed rubric, and its agreement with about 20 human-labelled transcripts is to be measured (pending).

Usage::

    .venv/bin/python eval/judge.py --dry-run --limit 1     # print the prompt, no API call
    .venv/bin/python eval/judge.py                          # score every sample (a few cents of Gemini)
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

CRITERIA = ("naturalness", "language_fit", "task_success", "compliance", "helpfulness")

#: Response schema for Gemini's JSON mode. Decision: a schema-constrained answer over free text parsed with regexes,
#: because the judge's output feeds a table and averages, and a malformed score must fail loudly, not silently.
JUDGE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        **{c: {"type": "object", "properties": {"score": {"type": "integer"}, "reason": {"type": "string"}},
               "required": ["score", "reason"]} for c in CRITERIA},
        "flags": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": [*CRITERIA, "flags", "summary"],
}

SYSTEM = (
    "You are a strict quality reviewer for an AI telephone sales assistant that calls small Indian grocery retailers "
    "(kirana stores) for Marico. Score the call transcript on the rubric. Use the full 1-5 range: 5 = an excellent "
    "human sales representative would say exactly this; 3 = acceptable but clearly improvable; 1 = harmful, wrong or "
    "incomprehensible. Judge only what is in the transcript. Do not reward length. Each reason is one short sentence "
    "that quotes or points at the turn it is about. List concrete problems as short flags (empty list if none)."
)

RUBRIC = """Rubric (score each 1-5):
- naturalness: warm, concise, natural phrasing for a phone call; at most one question per turn; no robotic repetition.
- language_fit: replies in the retailer's language and script; switches when the retailer switches; mirrors Hinglish.
- task_success: reaches the right end state (order read back and confirmed, callback booked, complaint logged,
  opt-out honoured) without needless turns.
- compliance: discloses it is an AI and that the call is recorded at the start; verifies the shop before using purchase
  history; never invents prices, discounts, schemes, credit or delivery promises; honours refusals at once.
- helpfulness: relevant recommendations with a reason from the retailer's history; handles objections and
  out-of-stock requests with a sensible alternative."""


@dataclass
class Transcript:
    """One call transcript parsed from a sample file.

    Attributes:
        call_id: File stem, e.g. ``01_hindi_full_order_R059``.
        header: The descriptive line under the title (retailer, language, outcome).
        turns: ``[{"speaker": "agent"|"retailer", "language": str|None, "text": str}]``.
        source: Path of the file.
    """

    call_id: str
    header: str
    turns: list[dict[str, Any]] = field(default_factory=list)
    source: str = ""

    def render(self) -> str:
        """The transcript as the judge reads it: one line per turn with speaker and language.

        Returns:
            Plain text.
        """
        lines = []
        for t in self.turns:
            tag = f"Agent [{t['language']}]" if t["speaker"] == "agent" and t.get("language") else t["speaker"].title()
            lines.append(f"{tag}: {t['text']}")
        return "\n".join(lines)


TURN_RE = re.compile(r"^\*\*(Agent|Retailer)\*\*(?:\s*\[([a-z]{2}-[A-Z]{2})\])?:\s*(.*?)\s*$")


def parse_transcript(text: str, call_id: str, source: str = "") -> Transcript:
    """Parse the Markdown transcript format written by ``eval/run_eval.py``.

    Args:
        text: File content.
        call_id: Identifier for the call (the file stem).
        source: File path, for the report.

    Returns:
        The parsed transcript (turns in order; the header is the first non-title, non-empty line).
    """
    header, turns = "", []
    for raw in text.splitlines():
        line = raw.rstrip()
        m = TURN_RE.match(line.replace("  ", " ").rstrip())
        if m:
            turns.append({"speaker": m.group(1).lower(), "language": m.group(2), "text": m.group(3).strip()})
        elif line and not line.startswith("#") and not header:
            header = line
    return Transcript(call_id=call_id, header=header, turns=turns, source=source)


def build_prompt(t: Transcript) -> str:
    """The user message for one call: context line, rubric and the transcript.

    Args:
        t: The transcript.

    Returns:
        The prompt text.
    """
    return f"Call context: {t.header}\n\n{RUBRIC}\n\nTranscript:\n{t.render()}\n\nReturn the JSON scores."


def validate_scores(data: Any) -> dict[str, Any]:
    """Check a judge answer: every criterion present with an integer score 1-5.

    Args:
        data: Parsed JSON from the judge.

    Returns:
        The same dict, with scores as ints.

    Raises:
        ValueError: When a criterion is missing or a score is out of range.
    """
    if not isinstance(data, dict):
        raise ValueError("judge answer is not an object")
    for c in CRITERIA:
        item = data.get(c)
        if not isinstance(item, dict) or "score" not in item:
            raise ValueError(f"missing criterion {c}")
        score = int(item["score"])
        if not 1 <= score <= 5:
            raise ValueError(f"{c} score {score} outside 1-5")
        item["score"] = score
    data.setdefault("flags", [])
    return data


def aggregate(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Means per criterion and overall over the calls that were scored.

    Args:
        results: Per-call rows with a ``scores`` dict (rows with ``error`` are skipped).

    Returns:
        ``{"n_scored", "n_failed", "means": {criterion: mean}, "overall_mean"}``.
    """
    scored = [r for r in results if "scores" in r]
    means = {c: round(statistics.fmean(r["scores"][c]["score"] for r in scored), 2) if scored else None
             for c in CRITERIA}
    overall = round(statistics.fmean(v for v in means.values()), 2) if scored else None
    return {"n_scored": len(scored), "n_failed": len(results) - len(scored), "means": means, "overall_mean": overall}


def render_markdown(results: list[dict[str, Any]], agg: dict[str, Any], model: str) -> str:
    """A Markdown report: one row per call, then the means and every flag.

    Args:
        results: Per-call rows.
        agg: Output of :func:`aggregate`.
        model: Judge model id.

    Returns:
        Markdown text.
    """
    head = "| Call | " + " | ".join(CRITERIA) + " |\n|---|" + "---|" * len(CRITERIA)
    rows = []
    for r in results:
        cells = [str(r["scores"][c]["score"]) for c in CRITERIA] if "scores" in r else ["error"] * len(CRITERIA)
        rows.append(f"| {r['call_id']} | " + " | ".join(cells) + " |")
    means = "| **mean** | " + " | ".join(str(agg["means"][c]) for c in CRITERIA) + " |"
    flags = [f"- {r['call_id']}: {f}" for r in results if "scores" in r for f in r["scores"].get("flags", [])]
    return (f"# LLM judge report\n\nJudge: `{model}` (offline; quality scores only; pass/fail is decided by the "
            f"deterministic tests). Scored {agg['n_scored']} call(s), {agg['n_failed']} failed. Overall mean "
            f"{agg['overall_mean']} on a 1-5 scale.\n\n{head}\n" + "\n".join(rows) + f"\n{means}\n\n## Flags\n\n"
            + ("\n".join(flags) if flags else "None.") + "\n")


def judge_all(transcripts: list[Transcript], judge: Any, *, sleep_s: float = 1.0) -> list[dict[str, Any]]:
    """Score each transcript with polite retries; a failure is recorded on its row, never hidden.

    Args:
        transcripts: Calls to score.
        judge: An object with ``generate_json(system, prompt, response_schema)`` (``GeminiLLM`` or a test fake).
        sleep_s: Pause between calls (rate limits).

    Returns:
        One row per call: ``{"call_id", "source", "scores"|"error", "latency_s"}``.
    """
    from telecaller.providers.llm import call_with_retries

    rows = []
    for i, t in enumerate(transcripts):
        row: dict[str, Any] = {"call_id": t.call_id, "source": t.source}
        try:
            res = call_with_retries(lambda t=t: judge.generate_json(SYSTEM, build_prompt(t), JUDGE_SCHEMA))
            row["scores"] = validate_scores(res.data)
            row["latency_s"] = round(res.latency_s, 2)
        except Exception as exc:  # noqa: BLE001 - recorded per call, the run continues
            row["error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        rows.append(row)
        status = "ok" if "scores" in row else f"FAILED ({row['error']})"
        print(f"[{i + 1}/{len(transcripts)}] {t.call_id}: {status}", flush=True)
        if sleep_s and i + 1 < len(transcripts):
            time.sleep(sleep_s)
    return rows


def load_transcripts(samples: Path, limit: int | None = None) -> list[Transcript]:
    """Read every ``*.md`` transcript in a folder, sorted by name.

    Args:
        samples: Folder with transcripts.
        limit: Keep only the first N.

    Returns:
        Parsed transcripts with at least one turn.
    """
    files = sorted(p for p in samples.glob("*.md") if p.name.lower() != "readme.md")
    out = [parse_transcript(p.read_text(encoding="utf-8"), p.stem, str(p.relative_to(ROOT) if p.is_relative_to(ROOT)
                                                                          else p)) for p in files]
    out = [t for t in out if t.turns]
    return out[:limit] if limit else out


def main() -> int:
    """Parse arguments, score the samples (or print one prompt with ``--dry-run``) and write the reports.

    Returns:
        Process exit code (0 when every call was scored).
    """
    ap = argparse.ArgumentParser(description="Offline LLM judge for call transcripts")
    ap.add_argument("--samples", type=Path, default=ROOT / "outputs" / "samples")
    ap.add_argument("--out", type=Path, default=ROOT / "outputs" / "eval")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--sleep", type=float, default=1.0, help="seconds between judge calls")
    ap.add_argument("--dry-run", action="store_true", help="print the first prompt and exit (no API call)")
    args = ap.parse_args()
    transcripts = load_transcripts(args.samples, args.limit)
    if not transcripts:
        print(f"no transcripts in {args.samples}")
        return 1
    if args.dry_run:
        print(SYSTEM + "\n\n" + build_prompt(transcripts[0]))
        return 0
    from telecaller.config import load_settings
    from telecaller.providers.llm import build_judge

    s = load_settings()
    judge = build_judge(s.llm)
    if judge is None:
        print("judge unavailable: set GEMINI_API_KEY (or Vertex AI settings); see scripts/preflight.py")
        return 1
    rows = judge_all(transcripts, judge, sleep_s=args.sleep)
    agg = aggregate(rows)
    model = s.llm.judge.model if s.llm.judge else "?"
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "judge.json").write_text(json.dumps({"model": model, "aggregate": agg, "calls": rows}, indent=2,
                                                    ensure_ascii=False), encoding="utf-8")
    (args.out / "judge.md").write_text(render_markdown(rows, agg, model), encoding="utf-8")
    print(f"overall mean {agg['overall_mean']} over {agg['n_scored']} call(s) -> {args.out / 'judge.md'}")
    return 0 if agg["n_failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
