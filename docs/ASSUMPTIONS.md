# Assumptions

Every assumption the prototype or the documents rely on, where it is used, and how a pilot would replace it with evidence.

| # | Assumption | Used in | How to validate |
|---|---|---|---|
| A1 | The data's as-of date is 2026-11-20; "Days since last order" counts from it | All recency logic | Confirm the snapshot date with the data owner |
| A2 | Billing price (0.8 x MRP) is what the retailer pays; the margin quoted is MRP minus billing price | Order value, objection handling | Distributor price lists |
| A3 | No case or box size exists, so any multi-unit word is clarified in selling units | Quantity normaliser (I4) | A case-pack master from the distributors |
| A4 | The workbook README's "Saffola Gold = 1-litre packs" applies only to retailers who buy only the 1 L pack | SKU resolver (D21) | Field check with retailers who buy both packs |
| A5 | A SKU is "due" when days since the last order cover its usual cycle (due ratio >= 1); 0.8 puts it on the repeat list | Planner, repeat list | Pilot: replenishment timeliness vs holdout |
| A6 | Safety stock of 7 days; suggestions capped at 1.5x the larger of the last two orders | How much to suggest | Pilot: acceptance of suggested quantities |
| A7 | Priority weights 35/25/15/15/10 and a 20-point stock-block penalty | Planner | A/B test of call order on strike rate |
| A8 | Sanity limit: 3x history (at least 6 units) per line; 3x the larger of typical order value and basket value per order | Re-confirmation (I5) | Audio replay: mishearings caught vs needless re-confirmations |
| A9 | Calling hours 09:00-21:00 local time, inside the retailer's preferred window unless it asks for a callback | Planner, callbacks | Counsel's review of current rules |
| A10 | Escalation SLAs: high 2 working hours, normal next calling window, low 2 days | Escalation packets | Desk capacity in the pilot |
| A11 | Synthetic voices are a fair first test of speech recognition | Model selection | Real retailer audio and native-speaker tests |
| A12 | Human calling-team costs and productivity ranges in `docs/IMPACT.md` | Unit economics | Marico's own tele-sales figures |
| A13 | Call outcomes per window (connect rate 65%, 3-minute calls) in `docs/ROADMAP.md` | Capacity model | Pilot call logs |
| A14 | Provider prices as published on 2026-12-08 (Sarvam's introductory LLM price ends 2026-12-31) | Cost per call | Contracted volume prices |
