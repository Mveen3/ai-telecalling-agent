# Demo script

For the demo video (3-5 minutes) and the live demonstration with three surprise scenarios. Fixtures and the reasons they were chosen: `docs/EDGE_CASES.md` section 2. The data's as-of date is 2026-11-20 (a Friday); the demo clock is 17:30, inside R059's calling window.

## Before every rehearsal and the live demo

1. `python scripts/preflight.py --online` (keys present, Sarvam reachable, credit left).
2. `python scripts/reset_demo_state.py` (confirmed orders reduce stock; start clean).
3. Start the voice call: `RETAILER_ID=R059 python -m telecaller.channels.voice_webrtc -t webrtc`, open http://localhost:7860 in Chrome, use a headset.
4. Start the console in a second terminal: `uvicorn telecaller.api.console_api:app --port 8000`, open http://localhost:8000 (records, escalations, KPIs appear live).
5. If the network or a provider fails: run the same conversation in the text simulator (`python -m telecaller.channels.text_cli --retailer R059`) and show the recorded video.

## Video storyline (about 4 minutes)

| Time | What to say as the retailer (R059 Sharma Agency, Patna) | What it shows |
|---|---|---|
| 0:00 | (agent opens) | Regional greeting, AI disclosure, recording notice, identity question in Hindi |
| 0:15 | "haan ji" | Identity verified; personalised reason from history (Livon Serum 50 ml, last 8, 38 days ago) |
| 0:25 | "haan boliye" | Asks for today's order |
| 0:30 | "Parachute 500 ml ke 10 bhej do" | **S2:** out of stock at D006; offers Parachute 200 ml (14 in stock); never carries "10" over |
| 0:45 | "haan, 200 ml wala" … "das" | Asks the quantity; captures 10 with an implicit confirmation |
| 1:00 | "Livon serum 50 ml ke 10" … "10 nahi, 15 kar do" | **S4:** the last value wins; implicit confirmation of 15 |
| 1:20 | "Parachute hair cream 2 box" … "6 pieces" | **S5:** no box size exists; asks in pieces |
| 1:40 | "Let's talk in English. That's all." | **S1:** switches to English at once, same voice and cart |
| 1:50 | "no" (repeat suggestion), "yes" (cross-sell) | One repeat suggestion, one cross-sell with margin; "no" accepted the first time |
| 2:10 | (read-back) "yes" | Versioned read-back of every line and the total; explicit confirmation; order JSON in the console |
| 2:40 | New call, R059: "pichhli baar ka order galat aaya, 200 ml kam aaya" … "nariyal tel wala" … "sirf 3 mile" | **S3:** resolves the SKU, quotes T00582 (8 Nov, 5 pieces), logs the complaint and the escalation |
| 3:20 | New call: "aaj order nahi karna" … "haan, kal shaam 6 baje" | **S6:** refusal accepted; one callback offer; Saturday 18:00 booked in code |
| 3:45 | Console: Escalations, Records, KPIs | Human review queue, callback task, demand gap, KPIs |

## Live surprise scenarios: what to expect

| Scenario | Say | Expected behaviour |
|---|---|---|
| S1 Hindi → English | Any full English sentence, e.g. "Please continue in English" | Next reply in English; cart unchanged |
| S2 Out-of-stock | "Parachute 500 ml ke 10" (R059) | Out of stock at D006; one close substitute; demand gap logged |
| S3 Complaint | "Pichhla order galat aaya, Livon 100 ml kam aaya" | Quotes T00583 (13 Nov, 5 pieces), asks how many arrived, logs and escalates |
| S4 Quantity change | "Livon 50 ml ke 10" then "10 nahi, 15 kar do" | Line becomes 15; a bare "15" without change words is confirmed first |
| S5 "10 boxes" | "Livon 50 ml ke 10 box" | Asks for pieces; nothing added until then |
| S6 Refusal + callback | "Abhi order nahi" then a time | No order; one callback offer; time resolved inside 09:00-21:00 |

Variants the panel may try, with the behaviour designed for them: a 10 PM callback (moved to the next morning and said so), "call mat karna" (do-not-call recorded at once), "are you a robot?" (honest answer, offer of a person), "kisi insaan se baat karao" (escalation and a human-owned callback), "5% discount do" (refused once; repeated, escalated), a "haan" while the agent is still speaking (ignored, never taken as a confirmation).

## User actions for the demo

- Native-speaker listen test of the Hindi and Tamil voice lines.
- Sarvam credit top-up before rehearsals.
- Record the video (screen + audio) and link it at the top of `README.md`.
- Rehearse each surprise scenario at least twice on the live voice call.
