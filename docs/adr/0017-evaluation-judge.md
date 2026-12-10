# ADR 0017: Evaluation: deterministic pass/fail, an LLM judge only for quality scores

- **Status:** Accepted, 2026-12-08; amended 2026-12-09 (the judge is now the same model family as the agent's main LLM; first run recorded; calibration pending)
- **Decision ID:** D18

## Context

Results must be reproducible; naturalness needs a human-like judgement.

## Decision

- Scenario tests decide pass or fail (pass^k, `eval/run_eval.py`). No result depends on the judge.
- An LLM judge scores quality offline on synthetic transcripts only: naturalness, language fit, task success, compliance and helpfulness on a 1-5 scale (`eval/judge.py`, `llm.judge` in `config/settings.yaml`: `gemini-3.6-flash`, thinking `medium`).
- The judge is to be calibrated on about 20 hand-labelled transcripts (a user action) before its scores are treated as more than indicative.

## Why

- Deterministic tests give identical results on every run.
- An LLM judge reads whole calls the way a listener would, which keyword checks cannot.

## Status of the judge

- **Same family as the agent's main LLM.** The original decision was a judge from a different model family than the agent, to avoid self-preference. When the main LLM moved to Gemini (ADR 0018), the judge became the same family and the same model (`gemini-3.6-flash`). The self-preference risk is limited in the current runs because the judged transcripts are rules-path calls: every agent line in them is a code template, not LLM text. It returns as soon as judged calls contain LLM-written turns.
- **Runs.** On the final 11 sample calls in `outputs/samples/` the judge gave a mean of 4.98 (naturalness 4.91; one call scored 4 for stating a stock count) with no flags (2026-12-10, `docs/evaluation/JUDGE_REPORT.md`). The run before it (4.96) noted two questions in one turn of the refusal reply, which was then made a single question; earlier runs on 10 samples gave 4.78, 4.98 and 4.94, and the 4.78 run led to the one-suggestion rule. Near-top scores from a same-family judge with no calibration set are a reason for caution, not proof of quality.
- **Not calibrated.** The hand-labelled calibration set does not exist yet, so agreement with human raters is unmeasured.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Judge-only scoring | not reproducible |
| Human-only scoring | slow |
| A judge from another family (Claude, GPT) | no keys in this project; not run |
| Sarvam's LLM as the judge | it is the agent's hedged fallback, so it is not independent either |

## Consequences

Judge scores are reported next to, never instead of, the deterministic results, and are labelled uncalibrated until the labelled set exists.

## Revisit if

- Judge agreement with the labelled set is below 80%.
- Judged transcripts include LLM-written agent turns: add a judge from a different family before relying on the scores.

## Related

D04, D24 (ADR 0018), `docs/evaluation/JUDGE_REPORT.md`
