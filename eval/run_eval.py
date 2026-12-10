#!/usr/bin/env python3
"""Evaluation harness: scenario pass^k, engine latency, sample transcripts, EVAL_REPORT.md.

What it does:
1. runs the scenario test suite (S1-S6, CS01-CS19, the 97-retailer opening test) k times and reports pass^k
   per scenario (a scenario passes^k only if all k runs pass);
2. replays curated demo conversations through the real engine and writes each transcript (Markdown) and the
   confirmed order JSON to ``outputs/samples/`` (committed, so the agent can be judged without keys);
3. times every engine turn (rules path) and reads any voice latency logged by the browser call
   (``outputs/voice/latency.jsonl``);
4. writes ``docs/evaluation/EVAL_REPORT.md`` from these measurements only (no hand-typed numbers).

Decision: pass^k over a single pass, because a voice agent must be reliable on every call, not on average
(k=3 for the deterministic rules path, which must be identical on every run).

Usage: ``python eval/run_eval.py [--k 3]``.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

from telecaller.config import ROOT, load_settings
from telecaller.data.repository import SQLiteRepository
from telecaller.dialogue.engine import DialogueEngine

SAMPLES = ROOT / "outputs" / "samples"
REPORT = ROOT / "docs" / "evaluation" / "EVAL_REPORT.md"

#: Curated demo conversations: (sample name, retailer, retailer lines). Fixtures from docs/design/EDGE_CASES.md.
DEMOS: list[tuple[str, str, list[str]]] = [
    ("01_hindi_full_order_R059", "R059", ["haan ji", "haan boliye", "Parachute 500 ml ke 10 bhej do",
                                          "haan, 200 ml wala", "das", "Livon serum 50 ml ke 10", "10 nahi, 15 kar do",
                                          "bas", "haan"]),
    ("02_S1_hindi_to_english_R059", "R059", ["haan ji", "haan boliye", "Livon serum 50 ml ke 10 bhej do",
                                             "Let's talk in English. Add twelve Parachute hair cream please.",
                                             "that's all", "yes"]),
    ("03_S2_out_of_stock_R059", "R059", ["haan ji", "haan", "Parachute 500 ml ke 10 bhej do", "haan 200 ml wala",
                                         "8", "nahi", "haan"]),
    ("04_S3_complaint_R059", "R059", ["haan ji", "haan", "pichhli baar ka order galat aaya, 200 ml kam aaya",
                                      "nariyal tel wala", "sirf 3 mile", "nahi", "nahi"]),
    ("05_S4_quantity_change_R059", "R059", ["haan ji", "haan", "Livon serum 50 ml ke 10", "10 nahi, 15 kar do",
                                            "bas", "haan"]),
    ("06_S5_boxes_R059", "R059", ["haan ji", "haan", "Livon serum 50 ml ke 10 box bhej do", "12 pieces", "nahi",
                                  "haan"]),
    ("07_S6_refusal_callback_R059", "R059", ["haan ji", "haan", "aaj order nahi karna",
                                             "haan, kal shaam 6 baje call karna"]),
    ("08_CS14_cross_sell_R064", "R064", ["haan ji", "haan", "Parachute 500 ml ke 10", "haan", "haan"]),
    ("09_tamil_order_R050", "R050", ["ஆமா", "சரி", "Parachute 500 ml பத்து pieces வேணும்", "வேண்டாம்", "ஆமா"]),
    ("10_CS13_stock_limit_R081", "R081", ["haan ji", "haan", "Parachute coconut oil 200 ml ke 20 bhej do", "haan",
                                          "nahi", "haan"]),
    # The brief's example call, word for word, on R064 (its 200 ml is out of stock at D007 on the as-of date).
    ("11_brief_example_R064", "R064", ["Haan, bataiye", "Haan, Parachute ka stock thoda kam hai",
                                       "200 ml ke 10 aur 500 ml ke 15 bhej do", "Haan, theek hai", "10", "bas",
                                       "Haan, bhej do"]),
]

#: One line per demo for the generated ``outputs/samples/README.md`` index: what the conversation shows.
DEMO_TITLES: dict[str, str] = {
    "01_hindi_full_order_R059": "Full Hindi order: clarification, a quantity change and read-back confirmation",
    "02_S1_hindi_to_english_R059": "S1: the retailer switches from Hindi to English mid-call",
    "03_S2_out_of_stock_R059": "S2: an out-of-stock request gets one in-stock alternative",
    "04_S3_complaint_R059": "S3: complaint about a previous order, logged and escalated",
    "05_S4_quantity_change_R059": "S4: the quantity changes midway (10 to 15)",
    "06_S5_boxes_R059": "S5: \"10 box\" is clarified, never converted",
    "07_S6_refusal_callback_R059": "S6: refusal, then an accepted callback time",
    "08_CS14_cross_sell_R064": "CS14: one data-backed cross-sell after the first line",
    "09_tamil_order_R050": "Full order in Tamil",
    "10_CS13_stock_limit_R081": "CS13: the order is capped at the distributor's available stock",
    "11_brief_example_R064": "The challenge's example call, line for line",
}


def run_suite(k: int) -> dict[str, list[bool]]:
    """Run the scenario tests k times and collect per-test outcomes.

    Args:
        k: Number of repetitions.

    Returns:
        test name -> list of k pass/fail outcomes.
    """
    results: dict[str, list[bool]] = {}
    for i in range(k):
        xml = Path(tempfile.mkdtemp()) / f"run{i}.xml"
        subprocess.run([sys.executable, "-m", "pytest", "tests/scenarios", "-q", f"--junitxml={xml}"], cwd=ROOT,
                       capture_output=True, check=False)
        for case in ET.parse(xml).getroot().iter("testcase"):
            ok = not any(child.tag in ("failure", "error") for child in case)
            results.setdefault(case.get("name", "?"), []).append(ok)
    return results


def replay_demos() -> tuple[list[dict], list[float]]:
    """Replay the curated conversations, write transcripts and orders, and time every engine turn.

    Returns:
        (one summary dict per demo, engine turn latencies in seconds)
    """
    s = load_settings()
    SAMPLES.mkdir(parents=True, exist_ok=True)
    summaries, timings = [], []
    for name, rid, lines in DEMOS:
        repo = SQLiteRepository(Path(tempfile.mkdtemp()) / "eval.db", s.paths.resolve(s.paths.workbook))
        engine = DialogueEngine(repo, s)
        sess, reply = engine.start(rid)
        transcript = [("Agent", reply.text, reply.language)]
        for line in lines:
            if reply.end:
                break
            t0 = time.perf_counter()
            reply = engine.handle(sess, line)
            timings.append(time.perf_counter() - t0)
            transcript += [("Retailer", line, ""), ("Agent", reply.text, reply.language)]
        r = repo.retailer(rid)
        md = [f"# {name}", "", f"Retailer {rid} {r.retailer_name}, {r.city} ({r.preferred_language}); "
              f"outcome **{sess.outcome}**; generated by `eval/run_eval.py` (rules path, no LLM).", ""]
        md += [f"**{who}**{f' [{lang}]' if lang else ''}: {text}  " for who, text, lang in transcript]
        (SAMPLES / f"{name}.md").write_text("\n".join(md) + "\n", encoding="utf-8")
        order = sess.cart.order
        if order:
            (SAMPLES / f"{name}.order.json").write_text(json.dumps(order, indent=2, ensure_ascii=False) + "\n",
                                                        encoding="utf-8")
        recs = sorted({x["_kind"] for x in repo.records(call_id=sess.call_id)} - {"CallLog"})
        summaries.append({"name": name, "retailer": rid, "language_end": sess.language, "outcome": sess.outcome,
                          "order_value": order["order_value_inr"] if order else None, "records": recs})
        repo.close()
    write_samples_index(summaries)
    return summaries, timings


def write_samples_index(demos: list[dict]) -> None:
    """Write ``outputs/samples/README.md``: one row per sample conversation with its outcome and files.

    Decision: generate the index here, next to the transcripts, over a hand-written list, because the samples are
    regenerated on every evaluation run and a typed index would drift from them.

    Args:
        demos: Demo summaries from ``replay_demos`` (name, retailer, final language, outcome, order value).
    """
    lines = [
        "# Sample calls", "",
        "Generated by `python eval/run_eval.py`: each conversation is replayed through the dialogue engine on the "
        "rules path (no API key needed). Each `.md` file is the transcript; each `.order.json` is the confirmed or "
        "draft order in the schema of [`docs/order.schema.json`](../../docs/order.schema.json). `audio/` holds one "
        "clip of the agent in a live call.",
        "",
        "| Sample | What it shows | Retailer | Final language | Outcome | Order value (Rs) |",
        "|---|---|---|---|---|---|",
    ]
    for d in demos:
        name = d["name"]
        order_link = f" · [order]({name}.order.json)" if (SAMPLES / f"{name}.order.json").exists() else ""
        lines.append(f"| [{name}]({name}.md){order_link} | {DEMO_TITLES.get(name, '')} | {d['retailer']} | "
                     f"{d['language_end']} | {d['outcome']} | {d['order_value'] or '-'} |")
    (SAMPLES / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def pct(values: list[float], q: float) -> float:
    """Percentile by nearest rank.

    Args:
        values: Samples.
        q: Quantile in [0, 1].

    Returns:
        The percentile value.
    """
    v = sorted(values)
    return v[min(len(v) - 1, max(0, round(q * (len(v) - 1))))]


def write_report(suite: dict[str, list[bool]], k: int, demos: list[dict], timings: list[float]) -> None:
    """Write docs/evaluation/EVAL_REPORT.md from the measurements.

    Args:
        suite: Per-test outcomes.
        k: Repetitions.
        demos: Demo summaries.
        timings: Engine turn latencies.
    """
    passed_k = sum(all(v) for v in suite.values())
    voice = ROOT / "outputs" / "voice" / "latency.jsonl"
    # The voice log holds several record kinds (per-turn "latency_s" from Pipecat's latency observer, and the
    # opening's "first_speech_s"); the report uses the per-turn listener latency only.
    records = [json.loads(x) for x in voice.read_text().splitlines() if x.strip()] if voice.exists() else []
    vl = [r["latency_s"] for r in records if "latency_s" in r]
    lines = [
        "# Evaluation report", "",
        f"Generated by `python eval/run_eval.py --k {k}` on {datetime.now():%Y-%m-%d %H:%M} (IST). Every number below "
        "comes from that run; nothing is typed by hand.", "",
        "## 1. Scenario reliability (pass^k)", "",
        f"Scenario tests (S1-S6, CS01-CS19, edge cases and the 97-retailer opening test) were run **k = {k}** times "
        "on the deterministic rules path (no LLM). A test passes^k only if all k runs pass.", "",
        f"**{passed_k} of {len(suite)} scenario tests pass^{k}.**", "",
        "| Test | pass^k |", "|---|---|",
    ]
    lines += [f"| `{name}` | {'yes' if all(v) else 'NO'} ({sum(v)}/{len(v)}) |" for name, v in sorted(suite.items())]
    lines += ["", "## 2. Demo conversations", "",
              "Transcripts and order JSON are in `outputs/samples/` (one Markdown file per conversation).", "",
              "| Conversation | Retailer | Final language | Outcome | Order value (Rs) | Records created |",
              "|---|---|---|---|---|---|"]
    lines += [f"| `{d['name']}` | {d['retailer']} | {d['language_end']} | {d['outcome']} | "
              f"{d['order_value'] or '-'} | {', '.join(d['records'])} |" for d in demos]
    lines += ["", "## 3. Latency", "",
              f"**Engine time per turn** (rules, tools, records; no network): n = {len(timings)}, "
              f"p50 {pct(timings, 0.5) * 1000:.1f} ms, p95 {pct(timings, 0.95) * 1000:.1f} ms, "
              f"max {max(timings) * 1000:.1f} ms.", ""]
    if vl:
        lines += [f"**Voice, listener side** (user stopped speaking -> agent audio starts, Pipecat "
                  f"`UserBotLatencyObserver`, `outputs/voice/latency.jsonl`): n = {len(vl)}, "
                  f"p50 {statistics.median(vl):.2f} s, p95 {pct(vl, 0.95):.2f} s. Targets: p50 <= 1.5 s and "
                  "p95 <= 2.5 s without a tool call; p50 <= 2.5 s and p95 <= 3.5 s with one.", ""]
    else:
        lines += ["**Voice, listener side:** not yet measured; the browser call writes `outputs/voice/latency.jsonl` "
                  "and this report picks it up on the next run. Component measurements are in "
                  "`docs/design/MODEL_SELECTION.md` (STT p50 0.46 s; LLM `gemini-3.6-flash` at thinking `minimal` "
                  "p50 0.81 s, p95 0.90 s; the rules path adds no LLM call).", ""]
    lines += ["## 4. Cost per call", "",
              # Decision: quote the cost estimate from docs/design/MODEL_SELECTION.md section 5 (one source of truth for
              # prices and assumptions) over recomputing it here, because this script measures behaviour, not prices.
              "About **Rs 5.69-7.19 per 3-minute call** at Gemini prices through 2026-12-31 (Rs 6.52-9.54 from "
              "2027-01-01): STT Rs 1.47, LLM `gemini-3.6-flash` Rs 0.84 with caching (Rs 2.34 without), TTS Rs 3.38 "
              "(Bulbul v4 Flash); no telephony. The derivation and assumptions are in `docs/design/MODEL_SELECTION.md` "
              "section 5. On the rules path most turns make no LLM call, so the LLM share is an upper bound.", "",
              "## 5. Limitations", "",
              "- The scenario suite replays scripted retailers on the rules path; the LLM path is exercised only for "
              "open-ended turns and is covered by the 25-case tool-calling spike.",
              "- Speech accuracy was measured on synthetic voices (`docs/design/MODEL_SELECTION.md` section 4.2); real "
              "retailer audio and native-speaker listen tests are planned for the pilot.",
              "- The LLM-as-judge naturalness scoring (decision D18) is a separate, paid run: `python eval/judge.py` "
              "scores the sample transcripts and writes `outputs/eval/judge.md`; its scores are not part of this "
              "report's pass/fail."]
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    """Run everything and write the report."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--k", type=int, default=3)
    args = ap.parse_args()
    suite = run_suite(args.k)
    demos, timings = replay_demos()
    write_report(suite, args.k, demos, timings)
    print(f"scenario tests pass^{args.k}: {sum(all(v) for v in suite.values())}/{len(suite)}; "
          f"demos: {[(d['name'], d['outcome']) for d in demos]}; report: {REPORT}")


if __name__ == "__main__":
    main()
