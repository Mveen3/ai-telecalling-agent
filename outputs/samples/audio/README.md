# Audio sample: a live hosted call (agent side)

`live_call_R059_agent.mp3` (43 s, mono MP3) is the agent's audio from one run of `scripts/e2e_live_demo.py` on 2026-12-10. That run uses the real providers: Sarvam `saaras:v4` speech-to-text, the rules-first engine with Gemini behind it, and the Sarvam Bulbul v4 Flash voice `sanchita_en_market` ("Sanchita"). A scripted phone joined as retailer R059 (Sharma Agency, Patna) and played synthetic test speech. Only the agent's audio was recorded, so the clip plays the agent's lines back to back, without the retailer's turns or the pauses between them.

| In the clip (about) | Agent says | Retailer before it (speech-to-text of the test audio) |
|---|---|---|
| 0:00-0:12 | नमस्ते! मैं Marico की ओर से Sanchita बोल रही हूँ, एक AI assistant। यह call quality के लिए record हो रही है; ऐसी calls नहीं चाहिए तो कभी भी बता दीजिए। क्या मैं Sharma Agency, Patna से बात कर रही हूँ? | (answers the call) |
| 0:12-0:21 | धन्यवाद! Livon Serum 50 ml शायद खत्म होने वाला होगा, पिछली बार 8 लिए थे, 38 दिन हो गए। दो मिनट बात कर सकते हैं? | "Haan ji boliye." |
| 0:21-0:35 | Livon Serum 100 ml, 12 पीस, ठीक है। एक छोटा suggestion: Saffola Active 1 litre आपके यहाँ जाता है; MRP 195, आपका rate 156, 39 रुपये margin। 2 भेज दूँ? | "Livon serum 100ml के 12 piece भेज दीजिए।" |
| 0:35-0:39 | Livon Serum 100 ml, 12 पीस. और कुछ? (cut short: the retailer starts talking over it and the agent stops) | "अब तक का order बता दीजिए।" |
| 0:39-0:43 | Saffola Gold 1 litre, 5 पैक, ठीक है। और कुछ? | "रुको, Saffola Gold 1 L के 5 भी जोड़ दो।" (spoken over the agent) |

Measured in the same run (15 of 15 checks passed):

- The first agent audio arrived 0.57 s after the call was answered.
- Each reply's audio started 0.67 s and 0.66 s after the retailer stopped speaking. That includes the 450 ms of silence the system waits to decide the retailer has finished.
- When the retailer talked over the agent, the agent stopped 2.02 s after the retailer started.
- The cart ended with P012 x 12 and P006 x 5. The scripted phone then hung up, so the outcome is `DROPPED` and no order was placed.

To reproduce, run `.venv/bin/python scripts/e2e_live_demo.py` with `SARVAM_API_KEY` and `GEMINI_API_KEY` in `.env`. It writes the agent audio to a temporary folder and prints the path.
