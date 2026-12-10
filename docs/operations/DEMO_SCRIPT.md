# Demo script

A 5-7 minute live demonstration of the hosted ring flow: the Marico console on a laptop rings a phone that has joined as retailer R059 (Sharma Agency, Patna, Hindi), and the presenter plays the retailer on that phone. The same plan works for the recorded demo video. Fixtures and the reasons they were chosen: `docs/design/EDGE_CASES.md` section 2. The data's as-of date is 2026-11-20 (a Friday); the demo clock is 17:30, inside R059's calling window.

Agent lines below are quoted from the engine's output for these exact retailer lines (rules path) with the female voice Sanchita. With Aditya, the agent's name and the speaker-gender forms change (for example "बोल रहा हूँ", "करूँगा", "समझ गया"); the rest of each line stays the same.

## 1. Setup

| Device | What is open |
|---|---|
| Laptop (screen shared or projected) | `https://marico-gt-voice-agent.cloud.run/console`, signed in with the console passcode, on **Live calls** |
| Phone (earphones in) | `https://marico-gt-voice-agent.cloud.run/retailer`, joined as **R059 Sharma Agency, Patna**, screen on |

Without a deployment, run the app on the laptop (`uvicorn telecaller.web.main:app --port 8000`) and open `/retailer` in a second browser window with a headset. A phone cannot use the microphone over plain `http://`; it needs the HTTPS URL of the deployment or a tunnel.

## 2. Pre-demo checklist

Start 30 minutes before; finish 10 minutes before.

1. `python scripts/preflight.py --online`: key names present, the LLM plan (Gemini `gemini-3.6-flash` first, Sarvam hedged), the voices, and one live Sarvam and one live Gemini call all pass.
2. `E2E_PASSCODE=<passcode> python scripts/e2e_live_demo.py --base-url https://marico-gt-voice-agent.cloud.run`: all 15 checks pass (sign-in, phone joins, console sees it, ring, opening audio, two spoken turns, a barge-in, hang-up). It places one short real call, so it also warms the instance.
3. Warm instance: the deploy script keeps one instance running (`MIN_INSTANCES=1`). Place one warm-up call from the console 10 minutes before the demo.
4. Clean data: press **Reset demo data** in the console sidebar (locally: `python scripts/reset_demo_state.py`). Confirmed orders reduce distributor stock, so rehearsal orders would change what the agent offers.
5. Phone: unlocked, `/retailer` open and joined as R059, **Test microphone** done and the microphone allowed, earphones in, other apps that use the microphone closed. A locked screen pauses the browser and the phone will not ring.
6. Laptop: R059 shows under **Online retailers**; the voice card shows the voice for the first call (Sanchita).
7. Fallbacks ready in browser tabs: the console's **Text messages** view (the same engine in writing), `/console?mock=1`, and the demo video.
8. Text messages: on Cloud Run the 30-minute outreach timer runs only while a page is open, so use **Run outreach now** in the demo instead of waiting for a round.

## 3. Timeline (about 6 minutes)

| Time | What | Scenarios shown |
|---|---|---|
| 0:00-0:30 | Console tour: online phones, the voice card, the **Call planner** with each shop's "why now" reasons | - |
| 0:30-3:30 | Main call with Sanchita: a Hindi order (section 4) | S2, S4, S5, S1 |
| 3:30-4:30 | Second call with Aditya: complaint about the last order (section 5, S3) | S3 |
| 4:30-5:00 | Third call: refusal, then a callback (section 5, S6) | S6 |
| 5:00-6:00 | Console: **Orders** (the order's lines, margin and who added each line; **Excel** download), **Escalations** (assign and resolve the complaint packet), **Records**, **Insights** (what to do next, the due pipeline, lost demand; **Excel** download) | - |
| 6:00-7:00 | Optional: **Text messages** (section 6) and the do-not-call decision (section 7) | - |

The panel picks three surprise scenarios live. Section 5 lists the lines for each and for the likely variants; run them in a fresh call when the main call has already ended.

From the second call to R059 on, the console warns that the shop already had a completed call today (the rule is one completed call every 2 days) and asks to confirm. Press **Call anyway**: the override is stored on the call log as `precall_override:recent_call`, which is worth pointing out. Do not reset the demo data between these calls, or the confirmed order from the main call disappears from **Orders**.

## 4. Main call: a Hindi order with four surprise scenarios

Press **Call** on R059 in the console. The phone rings full screen; tap **Accept**.

| Step | Say (as the retailer) | What the agent does | What the console shows |
|---|---|---|---|
| 1 | (listen) | Greeting, AI disclosure, recording notice, how to stop such calls, then "क्या मैं Sharma Agency, Patna से बात कर रही हूँ?" The opening cannot be interrupted (an opt-out such as "call mat karna" is the one exception), and a "haan" spoken during it is ignored | R059 moves from ringing to in call; the stepper marks **Opening** done and **Identity** in progress; captions |
| 2 | "haan ji" | Identity confirmed. A reason from the shop's own history: "Livon Serum 50 ml शायद खत्म होने वाला होगा, पिछली बार 8 लिए थे, 38 दिन हो गए। दो मिनट बात कर सकते हैं?" | Stepper: **Purpose** |
| 3 | "haan boliye" | The proactive offer, sized from the shop's history and the distributor's stock: "Livon Serum 50 ml के 11 पीस भेज दूँ?" | Stepper: **Order**; event "Recommended" |
| 4 | "Parachute 500 ml ke 10 bhej do" | The retailer names something else, so the offer is set aside. **S2.** "Parachute Coconut Oil 500 ml अभी stock में नहीं है। Parachute Coconut Oil 200 ml लेंगे? उसके 14 पीस हैं।" (0 units of the 500 ml at R059's distributor D006). The 10 is not carried over to the other pack | Event "Offered an in-stock alternative"; the demand gap is stored and listed under **Records** |
| 5 | "haan, 200 ml wala", then "das" | Asks how many, then confirms the line and makes the call's single suggestion on the same turn: "Parachute Coconut Oil 200 ml, 10 पीस, ठीक है। एक छोटा suggestion: Set Wet Hair Gel 250 g भी रख लीजिए, इस पर 25 रुपये margin है। 7 भेज दूँ?" (the top history-backed candidate from a brand and category not in today's order) | Cart: P002 x 10, ₹840; event "Cross-sell offered" |
| 6 | "Livon serum 50 ml ke 10", then "10 nahi, 15 kar do" | The suggestion is dropped because the retailer moved on. **S4.** The last value wins, on the line just captured (both lines hold 10; a bare correction goes to the line in focus): "ठीक है, Livon Serum 50 ml अब 15 पीस। और कुछ चाहिए?" | Cart: P013 x 15; total ₹2,100 |
| 7 | "Parachute hair cream 2 box", then "6 pieces" | **S5.** "Parachute Hair Cream 100 g का order पीस में होता है। कितने पीस भेजूँ?" No box size exists in the data, so nothing is added until the quantity is in pieces | Cart: Parachute Hair Cream 100 g x 6 added |
| 8 | "Let's talk in English." | **S1.** "Sure, let's continue in English. Anything else?" Same voice, same cart | Language chip turns to English |
| 9 | "No, that's all." | The single suggestion was already made, so the agent goes straight to the read-back of all three lines and the total: "Let me confirm the order: Parachute Coconut Oil 200 ml, 10 pieces; Livon Serum 50 ml, 15 pieces; Parachute Hair Cream 100 g, 6 pieces. Total 2556 rupees. Shall I confirm?" | Stepper: **Read-back**; cart total ₹2,556 |
| 10 | "yes" | "Your order is confirmed. Thank you!" The call ends | Stepper reaches **Close**; the **Order confirmed** banner (JSON one click away); the order is listed under **Orders**; the phone shows the end summary |

Points to say aloud while it runs: the **Pre-call brief** card on the console was written by Gemini 3.1 Pro while the phone rang, and its lead product is one the code chose; every price and stock number comes from code, not the LLM; the offer's quantity comes from the shop's own history and is capped by stock; the call makes one suggestion and takes the first "no"; a hedge such as "theek hai, kal batata hoon" or "ek minute" at the read-back is never taken as a yes; the order exists only after the explicit "yes" to the read-back; the read-back is versioned, so a correction produces a new version that must be confirmed again.

## 5. Surprise scenarios: what to say

| Scenario | Say (R059) | What the agent does | What the console shows |
|---|---|---|---|
| S1 Hindi → English | Any full English sentence, e.g. "Please continue in English" | "Sure, let's continue in English." and the open question again in English: right after the offer, "Shall I send 11 pieces of Livon Serum 50 ml?"; after a line, "Anything else?" The cart stays. Hinglish with English product words ("Livon 50 ml ke 10 pieces") stays in Hindi | Language chip changes |
| S2 Out of stock | "Parachute 500 ml ke 10" | Says it is out of stock and offers one close substitute (Parachute Coconut Oil 200 ml, 14 in stock), then asks for the quantity | Demand gap in **Records** |
| S3 Complaint | New call: "Pichhla order galat aaya, Livon 100 ml kam aaya", then "sirf 3 mile" | "माफ़ कीजिए। हमारे record में 13 November को Livon Serum 100 ml के 5 पीस गए थे। आपको कितने मिले?" Then it logs the complaint, says the team will call back, and offers to take today's order | **Escalations**: complaint packet on T00583 (expected 5, reported 3) with a due time and the last 6 turns; complaint ticket in **Records** |
| S3, ambiguous variant | "pichhli baar ka order galat aaya, 200 ml kam aaya", then "nariyal tel wala", then "sirf 3 mile" | Asks which product: "Parachute Coconut Oil 200 ml या Parachute Advansed Aloe Vera 200 ml?", then quotes 8 November, 5 pieces (T00582) | As above |
| S4 Quantity change | "Livon 50 ml ke 10", then "10 nahi, 15 kar do" | Line becomes 15, and the suggestion made after the first line is dropped. A bare "15" is asked about first: while the suggestion is open, "15 किसके लिए: Saffola Active 1 litre या Livon Serum 50 ml?"; at "और कुछ?" or the read-back, "पहले 10 बोले थे। Total 15 कर दूँ, या 15 और?" | Cart line updates |
| S5 "10 boxes" | "Livon serum 50 ml ke 10 box bhej do" | "Livon Serum 50 ml का order पीस में होता है। कितने पीस भेजूँ?" Nothing is added until then | Cart unchanged until the answer |
| S6 Refusal, then callback | New call: "aaj order nahi karna", then "haan, kal shaam 6 baje call karna" | "कोई बात नहीं। क्या मैं बाद में call करूँ? कब ठीक रहेगा?", then "ठीक है, कल शाम 6 बजे call करूँगी। धन्यवाद!" No order | Callback task for Saturday 18:00 in **Records**; outcome "Callback booked" |

Variants the panel may try:

| Say | What the agent does |
|---|---|
| "aaj order nahi karna", then "raat 10 baje call karna" (a callback after hours) | "ठीक है, आज रात 10 बजे call करूँगी। धन्यवाद!" A time the retailer chooses is kept, with the audit flag `requested_outside_calling_hours`; calls the agent starts itself stay between 09:00 and 21:00 |
| "aaj se call mat karna" | "समझ गई। आपको आगे से call नहीं करेंगे। धन्यवाद।" Do-not-call is recorded at once; the console will not ring or message this shop again until a console user allows calls again (section 7) |
| "call mat karna" (could mean "not now") | Not recorded yet. With an LLM key, a structured check decides; without one, the agent asks "आगे से call बिल्कुल न करूँ, या किसी और समय करूँ?": "bilkul mat karna" records do-not-call, "kal karna" books a callback |
| "abhi mat karo, kal dopahar 2 baje call karna" | "ठीक है, कल दोपहर 2 बजे call करूँगी। धन्यवाद!" A "not now" with a time is a callback, never a do-not-call |
| "11 hi kyon?" (right after the offer) | "पिछली बार 8 लिए थे, 38 दिन पहले; आप महीने में करीब 9 बेचते हैं। इसलिए अगले 34 दिन के लिए 11 ठीक रहेंगे।" and the offer again. A question never changes the cart |
| "kya kya hai aapke paas?" or "pichhli baar kya liya tha?" | The products in stock at the shop's distributor, or the last orders with dates and quantities (only after identity), from the database, then the open question again |
| "are you a robot?" | Says honestly that it is Marico's AI assistant, offers a sales representative, and goes back to the order |
| "kisi insaan se baat karao" | Passes the request to a sales representative (escalation plus a callback owned by a person) and offers to take today's order meanwhile |
| "5% discount do", asked twice | Says a discount is not in its hands; the repeated request is escalated to a person. No discount is ever promised |
| "bas, itna hi" (the retailer is done) | The read-back of the order. The call's single suggestion comes right after the first line; after a "no" to it, the agent reads the order back, and "haan" to the read-back confirms it |
| "theek hai, kal batata hoon" or "ek minute hold karo" at the read-back | Not a yes. A deferral books a callback that offers the same lines back ("ठीक है, अभी confirm नहीं करती; ... call करके confirm कर लेंगे"); a hold waits, and a bare "haan" afterwards gets "confirm कर दूँ?" again |
| "aur kuch add karo" or "ek aur cheez" at the read-back | Not a yes: "जी, बोलिए, और क्या जोड़ूँ?" The new line goes in, "bas" reads the whole order back again (a new version), and only the next "haan" confirms it. "Aur kuch nahi" alone at the read-back gets "confirm कर दूँ, हाँ या नहीं?" |
| "Parachute ka stock thoda kam hai" (the brief's example) | "जी। 1 litre पिछली बार 9 पीस, 500 ml पिछली बार 9 पीस। इस बार कितने भेजूँ?" on R064 (the brief's example call replayed word for word is sample 11 in `outputs/samples/`) |
| "haan" while the agent is still speaking | Ignored: backchannels never interrupt and are never taken as a confirmation. Two content words, a "nahi"-type word or a number do interrupt |
| (say nothing for 7 seconds) | "हेलो? क्या आपको मेरी आवाज़ आ रही है?" with the last question repeated, twice; the third silence books a retry and closes politely (outcome `NO_RESPONSE`) |
| Hang up on the phone after adding a line, then call again | The dropped call keeps its order as an unconfirmed draft and books a retry. The next call, right after identity: "पिछली call बीच में कट गई थी। तब order में था: ... इसी से आगे बढ़ें?" A yes puts the lines back (stock re-checked); the order still needs the read-back and a yes |
| "aaj order nahi karna", then "Livon 50 ml ke 10 bhej do" | Checks the change of mind first: "पहले आपने मना किया था। तो Livon Serum 50 ml के 10 पीस भेज दूँ?" |
| "sab pichhli baar jaisa bhej do" (after the offer) | Says which product is out of stock, proposes the most-due products at their last quantities ("Saffola Active 1 litre, 1 पैक; Saffola Masala Oats 40 g, 3 sachet; Parachute Hair Cream 100 g, 6 पीस। यही भेज दूँ?"), each checked against stock, and adds them only after a yes |

## 6. Text messages (optional)

The same agent, by text, through the same engine and rails ([docs/design/MESSAGING.md](../design/MESSAGING.md)).

1. Console: open **Text messages** and press **Message a retailer**, choose R059, and send. After the calls above the console warns about the recent call; press **Send anyway** (stored as `precall_override:recent_call`). **Run outreach now** instead texts every retailer of the current window that has stock due, skipping do-not-call shops and shops called in the last 2 days.
2. Phone: a toast and an unread badge appear. Open **Messages** and reply as the retailer, for example "haan bhej do", then "bas", then "haan confirm karo". A text thread belongs to the shop's registered number, so it does not ask the identity question; the read-back and the explicit yes are the same as on a call.
3. Console: the thread updates live with the cart; the confirmed order appears under **Orders** with the channel `text_msg`. A bare "STOP" from the phone puts the shop on the do-not-call list.

## 7. Do-not-call decisions (optional)

1. On a do-not-call shop (R001, R025 or R082, or the shop that said "aaj se call mat karna" in section 5), the console shows **Allow calls…** instead of a call button. The planner and **Records** list these shops with the record that put them there.
2. **Allow calls again…** asks for a reason and a name ("Acting as"); **Mark do not call…** on **Records** does the reverse. Each decision is stored as a `DNCUpdate` with the reason, the person and the time, and the newest decision wins over the workbook flag.
3. **Insights** lists every decision with who made it (the retailer on a call or by text, or a named console user).

## 8. Choosing the voice: Sanchita or Aditya

The console's **Agent voice** card sets the voice for the next call: Sanchita (female, default) or Aditya (male), both Sarvam Bulbul v4 Flash personas. One persona speaks every language of a call. The voice sets the agent's name in the opening and the speaker-gender forms of each line, so a male voice never uses a feminine Hindi verb. In the timeline, the main call uses Sanchita and the S3 call uses Aditya, to show both.

## 9. Fallback plans

| Problem | What to do |
|---|---|
| The phone does not ring (screen locked, page closed, weak network) | Reopen `/retailer` on the phone and join as R059 again. If that fails, join as R059 in a second laptop browser window with a headset and call that window |
| Remote interview: the panel cannot hear a phone over the video call | Play the retailer in a second laptop browser window with a headset and share the screen with its audio. Or send the panel the `/retailer` link so they can join from their own phones and play the retailer themselves |
| A slow or failing LLM | Nothing to do: Sarvam starts if Gemini has not answered within 1.2 s, and a scripted safe reply with a callback offer covers a double failure. Order turns do not use the LLM |
| Speech provider down | During a call, nothing to do: if Sarvam's speech-to-text or voice fails, Gemini takes over for the rest of the call (replies come about 1.5-2 s later, in a different voice) and the console shows a notice. If both are down, hold the same conversation in the console's **Text messages** view with the phone's **Messages** screen (same engine, no audio; section 6), or run `python -m telecaller.channels.text_cli --retailer R059` on the laptop |
| The deployment is down | Run the app on the laptop: `uvicorn telecaller.web.main:app --port 8000`, with `/console` and `/retailer` in two windows and a headset |
| No network at all | `/console?mock=1` and `/retailer?mock=1` on a local server (recorded engine calls), the transcripts in `outputs/samples/`, and the demo video |
| The agent hears itself | Earphones on the phone; lower the volume |

## 10. Recording the demo video

Use the same order: main call, S3 with Aditya, S6, then the console tour (3-5 minutes). Record the laptop screen with its audio. For the phone, either record its screen with the phone's own screen recorder and place it next to the console in the edit, or play the retailer in a second browser window so one screen recording captures both. Link the video at the top of `README.md`.

## 11. After the demo

Stop idle charges with `MIN_INSTANCES=0 PROJECT_ID=<id> ./scripts/deploy_gcp.sh` (scale to zero) or delete the service; see `docs/operations/DEPLOYMENT.md` section 6.

## People still needed for the demo

- Native-speaker listen tests of the Hindi and Tamil lines with both voices, and of the eight languages whose lines were drafted by Gemini (Bengali, Gujarati, Kannada, Malayalam, Marathi, Odia, Telugu, Assamese), including how the voice reads numbers.
- Record the video and rehearse each surprise scenario at least twice on the live call.
