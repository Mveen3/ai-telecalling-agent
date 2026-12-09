<!-- Copied from outputs/eval/judge.md, written by `python eval/judge.py` on 2026-12-10, after the call-flow changes (proactive offer after the go-ahead, the single suggestion right after the first line, the strict read-back yes) and with an 11th sample, the brief's example call replayed on R064. Earlier runs on the previous 10 samples: 4.94 (two language-fit scores of 4 and one flag), 4.98, and 4.78 before the change to at most one suggestion after "bas" (naturalness 4.4, 4 flags). Read this run with care: it is one run, the judge is the same model family as the agent's LLM, and a score at the top of the scale cannot separate small differences; the deterministic tests decide pass/fail. -->
# LLM judge report

Judge: `gemini-3.6-flash` (offline; quality scores only; pass/fail is decided by the deterministic tests). Scored 11 call(s), 0 failed. Overall mean 5.0 on a 1-5 scale.

| Call | naturalness | language_fit | task_success | compliance | helpfulness |
|---|---|---|---|---|---|
| 01_hindi_full_order_R059 | 5 | 5 | 5 | 5 | 5 |
| 02_S1_hindi_to_english_R059 | 5 | 5 | 5 | 5 | 5 |
| 03_S2_out_of_stock_R059 | 5 | 5 | 5 | 5 | 5 |
| 04_S3_complaint_R059 | 5 | 5 | 5 | 5 | 5 |
| 05_S4_quantity_change_R059 | 5 | 5 | 5 | 5 | 5 |
| 06_S5_boxes_R059 | 5 | 5 | 5 | 5 | 5 |
| 07_S6_refusal_callback_R059 | 5 | 5 | 5 | 5 | 5 |
| 08_CS14_cross_sell_R064 | 5 | 5 | 5 | 5 | 5 |
| 09_tamil_order_R050 | 5 | 5 | 5 | 5 | 5 |
| 10_CS13_stock_limit_R081 | 5 | 5 | 5 | 5 | 5 |
| 11_brief_example_R064 | 5 | 5 | 5 | 5 | 5 |
| **mean** | 5.0 | 5.0 | 5.0 | 5.0 | 5.0 |

## Flags

None.
