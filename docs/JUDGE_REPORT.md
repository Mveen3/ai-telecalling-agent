<!-- Copied from outputs/eval/judge.md, written by `python eval/judge.py` on 2026-12-09, after the opening gained the opt-out sentence (the only change to the transcripts). Earlier runs: 4.98 on the same calls before that sentence (naturalness 4.9, language fit 5.0, no flags), and 4.78 before the change to at most one suggestion after "bas" (naturalness 4.4, 4 flags). The two language-fit scores of 4 in this run are on lines that scored 5 in the previous run; the judge's reason is that the agent writes Hindi in Devanagari while the retailer typed Hindi in Latin script (the voice needs Devanagari text). -->
# LLM judge report

Judge: `gemini-3.6-flash` (offline; quality scores only; pass/fail is decided by the deterministic tests). Scored 10 call(s), 0 failed. Overall mean 4.94 on a 1-5 scale.

| Call | naturalness | language_fit | task_success | compliance | helpfulness |
|---|---|---|---|---|---|
| 01_hindi_full_order_R059 | 5 | 5 | 5 | 5 | 5 |
| 02_S1_hindi_to_english_R059 | 5 | 5 | 5 | 5 | 5 |
| 03_S2_out_of_stock_R059 | 5 | 4 | 5 | 5 | 5 |
| 04_S3_complaint_R059 | 4 | 5 | 5 | 5 | 5 |
| 05_S4_quantity_change_R059 | 5 | 5 | 5 | 5 | 5 |
| 06_S5_boxes_R059 | 5 | 4 | 5 | 5 | 5 |
| 07_S6_refusal_callback_R059 | 5 | 5 | 5 | 5 | 5 |
| 08_CS14_cross_sell_R064 | 5 | 5 | 5 | 5 | 5 |
| 09_tamil_order_R050 | 5 | 5 | 5 | 5 | 5 |
| 10_CS13_stock_limit_R081 | 5 | 5 | 5 | 5 | 5 |
| **mean** | 4.9 | 4.8 | 5.0 | 5.0 | 5.0 |

## Flags

- 04_S3_complaint_R059: multiple_questions_in_turn
