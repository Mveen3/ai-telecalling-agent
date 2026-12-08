"""Spoken lines per language, written in native script with English product words in Latin script.

Decision: every state-changing reply (a line added, out of stock, the read-back, a callback, an escalation)
comes from these templates filled with numbers from code, not from free LLM text. The facts in those turns
must be exactly right, templates add zero latency, and they cannot hallucinate. The LLM phrases only the
conversational turns (questions, objections), under output rails.

Coverage: the full set in Hindi, English and Tamil (the demo languages; Tamil is the largest non-Hindi group);
the opening, AI disclosure, identity question, read-back, confirmation, repeat request and closing in all 11
languages (P0: every callable retailer hears these in its Preferred_Language). Missing keys fall back to
English and are flagged, so the gap is visible, never silent. Native-speaker listen tests are a user action.

Persona (the voice decides the grammar): the agent's spoken name and grammatical gender come from the active
voice preset (``tts.voices`` in ``config/settings.yaml``: "Sanchita" is female, "Aditya" is male), never from
the templates. ``{agent}`` is filled with the preset's agent name, and every word that agrees with the SPEAKER is
written as an inline marker ``⟪feminine|masculine⟫``:

* Hindi: "बोल ⟪रही|रहा⟫ हूँ", "करूँ⟪गी|गा⟫", "सक⟪ती|ता⟫ हूँ", "समझ ⟪गई|गया⟫", "Marico ⟪की|का⟫ AI assistant";
* Marathi first-person present: "कर⟪ते|तो⟫"; Gujarati progressive: "કરી ⟪રહી|રહ્યો⟫ છું";
* person classifiers: Kannada "⟪ಒಬ್ಬಳು|ಒಬ್ಬ⟫" and Assamese "⟪এজনী|এজন⟫" ("one (woman/man)").

Only speaker-agreeing words carry a marker. Words that agree with another noun stay as written in both voices:
"यह call ... record हो रही है" agrees with "call", "हमारी team ... देखेगी" with "team", Gujarati "record થઈ રહ્યો છે"
with "call". First-person verbs in Tamil, Telugu, Malayalam, Bengali, Odia, Assamese and English carry no gender,
so those lines need no marker (only the classifiers above). The marker forms for Kannada, Marathi, Gujarati and
Assamese still need the native-speaker listen test (a user action) before they are called final.
REQ: FR-03, CS05, C-1, E35, E36.
"""

from __future__ import annotations

import re

#: Preferred_Language (sheet) -> language code (Sarvam codes; Odia is od-IN at Sarvam).
LANGUAGE_CODES = {"Hindi": "hi-IN", "English": "en-IN", "Tamil": "ta-IN", "Telugu": "te-IN", "Kannada": "kn-IN",
                  "Malayalam": "ml-IN", "Marathi": "mr-IN", "Gujarati": "gu-IN", "Bengali": "bn-IN",
                  "Odia": "od-IN", "Assamese": "as-IN"}

T: dict[str, dict[str, str]] = {
    "hi-IN": {
        "what_to_change": "क्या बदलना है?",
        "dnc_confirm": "आपको आगे से call न करें, सही समझा?",
        "continue_order": "आज का order ले लूँ?",
        "language_switched": "ठीक है, हिंदी में बात करते हैं।",
        # "बोल/बात कर ⟪रही|रहा⟫ हूँ" agree with the speaker; "record हो रही है" agrees with "call" and never changes.
        "opening": "नमस्ते! मैं Marico की ओर से {agent} बोल ⟪रही|रहा⟫ हूँ, एक AI assistant। यह call quality के लिए "
                   "record हो रही है। क्या मैं {shop}, {city} से बात कर ⟪रही|रहा⟫ हूँ?",
        "identity_retry": "माफ़ कीजिए, क्या यह {shop} है?",
        "wrong_party": "कोई बात नहीं, परेशानी के लिए माफ़ कीजिए। धन्यवाद!",
        "purpose": "धन्यवाद! {name} शायद खत्म होने वाला होगा, पिछली बार {last} लिए थे, {days} दिन हो गए। "
                   "दो मिनट बात कर सकते हैं?",
        "purpose_generic": "धन्यवाद! आपके order के लिए call किया है। दो मिनट बात कर सकते हैं?",
        "ask_order": "आज क्या भेजना है?",
        "anything_else": "और कुछ?",
        "line_added": "{name}, {qty} {unit}, ठीक है।",
        "line_changed": "ठीक है, {name} अब {qty} {unit}।",
        "line_removed": "ठीक है, {name} हटा दिया।",
        "oos": "{name} अभी stock में नहीं है। {alt_name} लेंगे? उसके {alt_stock} {alt_unit} हैं।",
        "oos_no_alt": "{name} अभी stock में नहीं है, और इसका कोई करीबी option नहीं है। Stock आते ही call करूँ?",
        "stock_limit": "{name} के सिर्फ़ {available} {unit} बचे हैं। {available} भेज दूँ?",
        "sanity_confirm": "{qty} {unit} बोला, सही है? आमतौर पर आप {usual} लेते हैं।",
        "ask_quantity": "{name} कितने {unit} चाहिए?",
        "ask_unit": "Box का size मेरे पास नहीं है। {name} कितने {unit} भेजूँ?",
        "clarify_sku": "कौन सा चाहिए: {options}?",
        "measure_clarify": "{volume} litre के लिए 1 litre के {n_small} pack या 5 litre के {n_big} pack?",
        "homophone": "{a} बोला या {b}?",
        "vague_qty": "पिछली बार {last} लिए थे। इस बार ठीक कितने भेजूँ?",
        "new_value_check": "पहले {old} बोले थे। Total {new} कर दूँ, या {new} और?",
        "repeat": "माफ़ कीजिए, आवाज़ साफ़ नहीं आई। एक बार फिर बताएँगे?",
        "repeat_2": "माफ़ कीजिए, line थोड़ी खराब है। फिर से बोलेंगे?",
        "partial": "{name}, ठीक है। कितने {unit}?",
        "not_found": "{text} हमारे पास नहीं है। Marico के products में से कुछ चाहिए?",
        "recommend": "{name} भी खत्म होने वाला होगा; पिछली बार {last} लिए थे, {days} दिन हो गए। {qty} भेज दूँ?",
        "cross_sell": "{name} आपके यहाँ जाता है; MRP {mrp}, आपका rate {price}, {margin} रुपये margin। {qty} भेज दूँ?",
        "cross_sell_new": "{name} try करेंगे? MRP {mrp}, आपका rate {price}, {margin} रुपये margin। {qty} भेज दूँ?",
        "readback_intro": "Order एक बार confirm कर लूँ:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "Total {total} रुपये। Confirm कर दूँ?",
        "confirmed": "Order confirm हो गया। धन्यवाद!",
        "changed": "ठीक है, बदल दिया।",
        "decline_ack": "कोई बात नहीं।",
        "callback_offer": "कोई बात नहीं। क्या मैं बाद में call करूँ? कब ठीक रहेगा?",
        "callback_booked": "ठीक है, {when} call करूँ⟪गी|गा⟫। धन्यवाद!",
        "callback_adjusted": "रात 9 बजे के बाद call नहीं कर सकते। {when} call करूँ?",
        "callback_ask_time": "कब call करूँ?",
        "dnc_ack": "समझ ⟪गई|गया⟫। आपको आगे से call नहीं करेंगे। धन्यवाद।",
        "human_ack": "मैं आपकी बात हमारे sales representative तक पहुँचा ⟪रही|रहा⟫ हूँ, वो आपको call करेंगे। तब तक आज "
                     "का order ले लूँ?",
        "robot_answer": "जी, मैं Marico ⟪की|का⟫ AI assistant हूँ। आप चाहें तो sales representative से बात करवा "
                        "सक⟪ती|ता⟫ हूँ।",
        "complaint_ack": "माफ़ कीजिए। हमारे record में {date} को {name} के {qty} {unit} गए थे। आपको कितने मिले?",
        "complaint_which_sku": "किस product में दिक्कत थी: {options}?",
        # "देखेगी/करेगी" agree with "team" (feminine), not with the speaker: no marker.
        "complaint_logged": "नोट कर लिया, माफ़ कीजिए। हमारी team इसे देखेगी और आपको call करेगी। आज का order ले लूँ?",
        "discount_refuse": "माफ़ कीजिए, rate में discount मेरे हाथ में नहीं है। Rate {price} ही रहेगा।",
        "insight_ack": "समझ ⟪गई|गया⟫, मैंने note कर लिया।",
        "discount_refuse_generic": "माफ़ कीजिए, rate में discount मेरे हाथ में नहीं है।",
        "stock_noted": "ठीक है, note कर लिया।",
        "price_answer": "{name}: MRP {mrp}, आपका rate {price}, margin {margin} रुपये।",
        "closing": "धन्यवाद, आपका दिन शुभ हो!",
        "system_failure": "माफ़ कीजिए, अभी system में दिक्कत है। थोड़ी देर में call करूँ?",
        "language_offer": "क्या हम Hindi या English में बात कर सकते हैं?",
        "filler": "एक second, stock check कर ⟪रही|रहा⟫ हूँ।",
        "busy": "कोई बात नहीं। कब call करूँ?",
        "unanswerable": "यह जानकारी अभी मेरे पास नहीं है। हमारे sales representative आपको call करके बताएँगे।",
        "low_understanding": "माफ़ कीजिए, line ठीक नहीं है। हमारे sales representative आपको call करेंगे।",
    },
    "en-IN": {
        "what_to_change": "What should I change?",
        "dnc_confirm": "Shall we stop calling you? Did I understand correctly?",
        "continue_order": "Shall I take today's order?",
        "language_switched": "Sure, let's continue in English.",
        "opening": "Hello! This is {agent}, an AI assistant calling from Marico. This call is recorded for quality. "
                   "Am I speaking with {shop}, {city}?",
        "identity_retry": "Sorry, is this {shop}?",
        "wrong_party": "No problem, sorry for the trouble. Thank you!",
        "purpose": "Thank you! Your {name} may be running low: last time you took {last}, {days} days ago. "
                   "Can we talk for two minutes?",
        "purpose_generic": "Thank you! I'm calling about your order. Can we talk for two minutes?",
        "ask_order": "What would you like today?",
        "anything_else": "Anything else?",
        "line_added": "{name}, {qty} {unit}, noted.",
        "line_changed": "Okay, {name} is now {qty} {unit}.",
        "line_removed": "Okay, I've removed {name}.",
        "oos": "{name} is out of stock right now. Would you like {alt_name} instead? There are {alt_stock} {alt_unit}.",
        "oos_no_alt": "{name} is out of stock, and there is no close alternative. Shall I call when it's back?",
        "stock_limit": "Only {available} {unit} of {name} are left. Shall I send {available}?",
        "sanity_confirm": "You said {qty} {unit}, is that right? You usually take {usual}.",
        "ask_quantity": "How many {unit} of {name}?",
        "ask_unit": "I don't have the box size. How many {unit} of {name} should I send?",
        "clarify_sku": "Which one: {options}?",
        "measure_clarify": "For {volume} litres: {n_small} packs of 1 litre, or {n_big} packs of 5 litres?",
        "homophone": "Did you say {a} or {b}?",
        "vague_qty": "Last time you took {last}. Exactly how many this time?",
        "new_value_check": "You said {old} earlier. Make it {new} in total, or {new} more?",
        "repeat": "Sorry, I couldn't hear that clearly. Could you say it again?",
        "repeat_2": "Sorry, the line is a bit unclear. Could you repeat that?",
        "partial": "{name}, okay. How many {unit}?",
        "not_found": "We don't have {text}. Would you like any Marico product?",
        "recommend": "{name} may be running low too: last time {last}, {days} days ago. Shall I send {qty}?",
        "cross_sell": "{name} sells at your store; MRP {mrp}, your rate {price}, a margin of {margin} rupees. "
                      "Shall I send {qty}?",
        "cross_sell_new": "Would you like to try {name}? MRP {mrp}, your rate {price}, a margin of {margin} rupees. "
                          "Shall I send {qty}?",
        "readback_intro": "Let me confirm the order:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "Total {total} rupees. Shall I confirm?",
        "confirmed": "Your order is confirmed. Thank you!",
        "changed": "Okay, changed.",
        "decline_ack": "No problem.",
        "callback_offer": "No problem. Shall I call you later? When would suit you?",
        "callback_booked": "Okay, I'll call {when}. Thank you!",
        "callback_adjusted": "We can't call after 9 PM. Shall I call {when}?",
        "callback_ask_time": "When shall I call?",
        "dnc_ack": "Understood. We won't call you again. Thank you.",
        "human_ack": "I'm passing your request to our sales representative, who will call you. Meanwhile, shall I "
                     "take today's order?",
        "robot_answer": "Yes, I'm Marico's AI assistant. If you prefer, I can arrange a call from a sales "
                        "representative.",
        "complaint_ack": "I'm sorry. Our records show {qty} {unit} of {name} sent on {date}. How many did you get?",
        "complaint_which_sku": "Which product had the problem: {options}?",
        "complaint_logged": "Noted, and I'm sorry. Our team will check and call you. Shall I take today's order?",
        "discount_refuse": "Sorry, discounts aren't in my hands. The rate stays {price}.",
        "insight_ack": "Understood, I've noted that.",
        "discount_refuse_generic": "Sorry, discounts aren't in my hands.",
        "stock_noted": "Okay, noted.",
        "price_answer": "{name}: MRP {mrp}, your rate {price}, margin {margin} rupees.",
        "closing": "Thank you, have a good day!",
        "system_failure": "Sorry, our system has a problem right now. Shall I call you back shortly?",
        "language_offer": "Could we speak in Hindi or English?",
        "filler": "One second, I'm checking the stock.",
        "busy": "No problem. When shall I call?",
        "unanswerable": "I don't have that information. Our sales representative will call and tell you.",
        "low_understanding": "Sorry, the line isn't clear. Our sales representative will call you.",
    },
    "ta-IN": {
        "what_to_change": "என்ன மாற்ற வேண்டும்?",
        "dnc_confirm": "இனி call செய்ய வேண்டாமா, சரியாகப் புரிந்தேனா?",
        "continue_order": "இன்றைய order எடுக்கட்டுமா?",
        "language_switched": "சரி, தமிழில் பேசலாம்.",
        # Tamil first-person verbs (-ஏன்) carry no gender, so Tamil lines need no ⟪f|m⟫ marker.
        "opening": "வணக்கம்! நான் Marico-விலிருந்து {agent} பேசுகிறேன், ஒரு AI assistant. இந்த call quality-க்காக "
                   "record செய்யப்படுகிறது. நான் {shop}, {city}-உடன் பேசுகிறேனா?",
        "identity_retry": "மன்னிக்கவும், இது {shop} தானா?",
        "wrong_party": "பரவாயில்லை, தொந்தரவுக்கு மன்னிக்கவும். நன்றி!",
        "purpose": "நன்றி! {name} தீர்ந்திருக்கலாம்; போன முறை {last} வாங்கினீர்கள், {days} நாள் ஆகிறது. இரண்டு "
                   "நிமிடம் பேசலாமா?",
        "purpose_generic": "நன்றி! உங்கள் order-க்காக call செய்தேன். இரண்டு நிமிடம் பேசலாமா?",
        "ask_order": "இன்று என்ன அனுப்பட்டும்?",
        "anything_else": "வேறு ஏதாவது?",
        "line_added": "{name}, {qty} {unit}, சரி.",
        "line_changed": "சரி, {name} இப்போது {qty} {unit}.",
        "line_removed": "சரி, {name} நீக்கிவிட்டேன்.",
        "oos": "{name} இப்போது stock-இல் இல்லை. {alt_name} வேண்டுமா? அது {alt_stock} {alt_unit} இருக்கிறது.",
        "oos_no_alt": "{name} இப்போது stock-இல் இல்லை, நெருக்கமான மாற்றும் இல்லை. Stock வந்ததும் call செய்யட்டுமா?",
        "stock_limit": "{name} வெறும் {available} {unit} மட்டுமே உள்ளது. {available} அனுப்பட்டுமா?",
        "sanity_confirm": "{qty} {unit} என்றீர்களா? வழக்கமாக {usual} வாங்குவீர்கள்.",
        "ask_quantity": "{name} எத்தனை {unit} வேண்டும்?",
        "ask_unit": "Box அளவு என்னிடம் இல்லை. {name} எத்தனை {unit} அனுப்பட்டும்?",
        "clarify_sku": "எது வேண்டும்: {options}?",
        "measure_clarify": "{volume} litre-க்கு 1 litre {n_small} pack-ஆ, 5 litre {n_big} pack-ஆ?",
        "homophone": "{a} என்றீர்களா, {b} என்றீர்களா?",
        "vague_qty": "போன முறை {last} வாங்கினீர்கள். இந்த முறை சரியாக எத்தனை அனுப்பட்டும்?",
        "new_value_check": "முன்பு {old} என்றீர்கள். மொத்தம் {new} ஆக்கட்டுமா, அல்லது இன்னும் {new}?",
        "repeat": "மன்னிக்கவும், சரியாகக் கேட்கவில்லை. மீண்டும் சொல்ல முடியுமா?",
        "repeat_2": "மன்னிக்கவும், line சரியில்லை. இன்னொரு முறை சொல்லுங்கள்?",
        "partial": "{name}, சரி. எத்தனை {unit}?",
        "not_found": "{text} எங்களிடம் இல்லை. Marico பொருட்களில் ஏதாவது வேண்டுமா?",
        "recommend": "{name}-உம் தீர்ந்திருக்கலாம்; போன முறை {last}, {days} நாள் ஆகிறது. {qty} அனுப்பட்டுமா?",
        "cross_sell": "{name} உங்கள் கடையில் விற்கிறது; MRP {mrp}, உங்கள் விலை {price}, {margin} ரூபாய் margin. "
                      "{qty} அனுப்பட்டுமா?",
        "cross_sell_new": "{name} முயற்சிக்கலாமா? MRP {mrp}, உங்கள் விலை {price}, {margin} ரூபாய் margin. "
                          "{qty} அனுப்பட்டுமா?",
        "readback_intro": "Order-ஐ ஒருமுறை சரிபார்க்கிறேன்:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "மொத்தம் {total} ரூபாய். Confirm செய்யட்டுமா?",
        "confirmed": "Order confirm ஆகிவிட்டது. நன்றி!",
        "changed": "சரி, மாற்றிவிட்டேன்.",
        "decline_ack": "பரவாயில்லை.",
        "callback_offer": "பரவாயில்லை. பிறகு call செய்யட்டுமா? எப்போது வசதி?",
        "callback_booked": "சரி, {when} call செய்கிறேன். நன்றி!",
        "callback_adjusted": "இரவு 9 மணிக்குப் பிறகு call செய்ய முடியாது. {when} call செய்யட்டுமா?",
        "callback_ask_time": "எப்போது call செய்யட்டும்?",
        "dnc_ack": "புரிகிறது. இனி உங்களுக்கு call செய்ய மாட்டோம். நன்றி.",
        "human_ack": "உங்கள் கோரிக்கையை எங்கள் sales representative-இடம் தெரிவிக்கிறேன்; அவர் உங்களை அழைப்பார். "
                     "அதுவரை இன்றைய order எடுக்கட்டுமா?",
        "robot_answer": "ஆம், நான் Marico-வின் AI assistant. வேண்டுமானால் sales representative-உடன் பேச வைக்கிறேன்.",
        "complaint_ack": "மன்னிக்கவும். எங்கள் record-இல் {date} அன்று {name} {qty} {unit} அனுப்பப்பட்டது. உங்களுக்கு "
                         "எத்தனை கிடைத்தது?",
        "complaint_which_sku": "எந்த பொருளில் பிரச்சனை: {options}?",
        "complaint_logged": "குறித்துக்கொண்டேன், மன்னிக்கவும். எங்கள் team இதைப் பார்த்து உங்களை அழைக்கும். இன்றைய "
                            "order எடுக்கட்டுமா?",
        "discount_refuse": "மன்னிக்கவும், தள்ளுபடி என் கையில் இல்லை. விலை {price} தான்.",
        "insight_ack": "புரிகிறது, குறித்துக்கொண்டேன்.",
        "discount_refuse_generic": "மன்னிக்கவும், தள்ளுபடி என் கையில் இல்லை.",
        "stock_noted": "சரி, குறித்துக்கொண்டேன்.",
        "price_answer": "{name}: MRP {mrp}, உங்கள் விலை {price}, margin {margin} ரூபாய்.",
        "closing": "நன்றி, நல்ல நாளாக அமையட்டும்!",
        "system_failure": "மன்னிக்கவும், இப்போது system-இல் சிக்கல். சிறிது நேரம் கழித்து call செய்யட்டுமா?",
        "language_offer": "Hindi அல்லது English-இல் பேசலாமா?",
        "filler": "ஒரு நொடி, stock பார்க்கிறேன்.",
        "busy": "பரவாயில்லை. எப்போது call செய்யட்டும்?",
        "unanswerable": "அந்த தகவல் என்னிடம் இல்லை. எங்கள் sales representative உங்களை அழைத்துச் சொல்வார்.",
        "low_understanding": "மன்னிக்கவும், line சரியில்லை. எங்கள் sales representative உங்களை அழைப்பார்.",
    },
    "te-IN": {
        "opening": "నమస్కారం! నేను Marico నుండి {agent} మాట్లాడుతున్నాను, ఒక AI assistant. ఈ call quality కోసం record "
                   "అవుతోంది. నేను {shop}, {city} తో మాట్లాడుతున్నానా?",
        "identity_retry": "క్షమించండి, ఇది {shop} నా?",
        "readback_intro": "Order ఒకసారి confirm చేసుకుంటాను:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "మొత్తం {total} రూపాయలు. Confirm చేయమంటారా?",
        "confirmed": "Order confirm అయింది. ధన్యవాదాలు!",
        "repeat": "క్షమించండి, సరిగ్గా వినిపించలేదు. మళ్ళీ చెప్పగలరా?",
        "closing": "ధన్యవాదాలు, మీ రోజు శుభంగా ఉండాలి!",
        "ask_order": "ఈరోజు ఏమి పంపమంటారు?",
        "line_added": "{name}, {qty} {unit}, సరే.",
    },
    "kn-IN": {
        # Kannada verbs here are gender-neutral, but the person classifier is not: ಒಬ್ಬಳು (a woman), ಒಬ್ಬ (a man).
        "opening": "ನಮಸ್ಕಾರ! ನಾನು Marico ಕಡೆಯಿಂದ {agent} ಮಾತನಾಡುತ್ತಿದ್ದೇನೆ, ⟪ಒಬ್ಬಳು|ಒಬ್ಬ⟫ AI assistant. ಈ call quality "
                   "ಗಾಗಿ record ಆಗುತ್ತಿದೆ. ನಾನು {shop}, {city} ಜೊತೆ ಮಾತನಾಡುತ್ತಿದ್ದೇನೆಯೇ?",
        "identity_retry": "ಕ್ಷಮಿಸಿ, ಇದು {shop} ಅಲ್ಲವೇ?",
        "readback_intro": "Order ಅನ್ನು ಒಮ್ಮೆ confirm ಮಾಡಿಕೊಳ್ಳುತ್ತೇನೆ:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "ಒಟ್ಟು {total} ರೂಪಾಯಿ. Confirm ಮಾಡಲೇ?",
        "confirmed": "Order confirm ಆಯಿತು. ಧನ್ಯವಾದಗಳು!",
        "repeat": "ಕ್ಷಮಿಸಿ, ಸರಿಯಾಗಿ ಕೇಳಿಸಲಿಲ್ಲ. ಮತ್ತೊಮ್ಮೆ ಹೇಳುವಿರಾ?",
        "closing": "ಧನ್ಯವಾದಗಳು, ನಿಮ್ಮ ದಿನ ಶುಭವಾಗಲಿ!",
        "ask_order": "ಇವತ್ತು ಏನು ಕಳುಹಿಸಲಿ?",
        "line_added": "{name}, {qty} {unit}, ಸರಿ.",
    },
    "ml-IN": {
        "opening": "നമസ്കാരം! ഞാൻ Marico-യിൽ നിന്ന് {agent} ആണ് സംസാരിക്കുന്നത്, ഒരു AI assistant. ഈ call quality-ക്കായി "
                   "record ചെയ്യുന്നുണ്ട്. ഞാൻ {shop}, {city}-യുമായാണോ സംസാരിക്കുന്നത്?",
        "identity_retry": "ക്ഷമിക്കണം, ഇത് {shop} ആണോ?",
        "readback_intro": "Order ഒന്ന് confirm ചെയ്യട്ടെ:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "ആകെ {total} രൂപ. Confirm ചെയ്യട്ടെ?",
        "confirmed": "Order confirm ആയി. നന്ദി!",
        "repeat": "ക്ഷമിക്കണം, ശരിയായി കേട്ടില്ല. ഒന്നുകൂടി പറയാമോ?",
        "closing": "നന്ദി, നല്ല ദിവസം ആശംസിക്കുന്നു!",
        "ask_order": "ഇന്ന് എന്താണ് അയയ്ക്കേണ്ടത്?",
        "line_added": "{name}, {qty} {unit}, ശരി.",
    },
    "mr-IN": {
        # "बोलत आहे" is gender-neutral; the first-person present "करते/करतो" is not, so it carries a marker.
        "opening": "नमस्कार! मी Marico कडून {agent} बोलत आहे, एक AI assistant. हा call quality साठी record होत आहे. मी "
                   "{shop}, {city} शी बोलत आहे का?",
        "identity_retry": "माफ करा, हे {shop} आहे का?",
        "readback_intro": "Order एकदा confirm कर⟪ते|तो⟫:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "एकूण {total} रुपये. Confirm करू का?",
        "confirmed": "Order confirm झाला. धन्यवाद!",
        "repeat": "माफ करा, नीट ऐकू आलं नाही. पुन्हा सांगाल का?",
        "closing": "धन्यवाद, तुमचा दिवस शुभ जावो!",
        "ask_order": "आज काय पाठवू?",
        "line_added": "{name}, {qty} {unit}, ठीक आहे.",
    },
    "gu-IN": {
        # "record થઈ રહ્યો છે" agrees with "call" (unchanged); "વાત કરી ⟪રહી|રહ્યો⟫ છું" agrees with the speaker.
        "opening": "નમસ્તે! હું Marico તરફથી {agent} બોલું છું, એક AI assistant. આ call quality માટે record થઈ રહ્યો "
                   "છે. શું હું {shop}, {city} સાથે વાત કરી ⟪રહી|રહ્યો⟫ છું?",
        "identity_retry": "માફ કરશો, શું આ {shop} છે?",
        "readback_intro": "Order એક વાર confirm કરી લઉં:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "કુલ {total} રૂપિયા. Confirm કરું?",
        "confirmed": "Order confirm થઈ ગયો. આભાર!",
        "repeat": "માફ કરશો, બરાબર સંભળાયું નહીં. ફરીથી કહેશો?",
        "closing": "આભાર, તમારો દિવસ શુભ રહે!",
        "ask_order": "આજે શું મોકલું?",
        "line_added": "{name}, {qty} {unit}, બરાબર.",
    },
    "bn-IN": {
        "opening": "নমস্কার! আমি Marico থেকে {agent} বলছি, একজন AI assistant। এই call quality-র জন্য record হচ্ছে। আমি "
                   "কি {shop}, {city}-র সঙ্গে কথা বলছি?",
        "identity_retry": "মাফ করবেন, এটা কি {shop}?",
        "readback_intro": "Order একবার confirm করে নিই:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "মোট {total} টাকা। Confirm করব?",
        "confirmed": "Order confirm হয়ে গেছে। ধন্যবাদ!",
        "repeat": "মাফ করবেন, ঠিক শুনতে পাইনি। আরেকবার বলবেন?",
        "closing": "ধন্যবাদ, আপনার দিন ভালো কাটুক!",
        "ask_order": "আজ কী পাঠাব?",
        "line_added": "{name}, {qty} {unit}, ঠিক আছে।",
    },
    "od-IN": {
        "opening": "ନମସ୍କାର! ମୁଁ Marico ତରଫରୁ {agent} କହୁଛି, ଜଣେ AI assistant। ଏହି call quality ପାଇଁ record ହେଉଛି। ମୁଁ "
                   "କ'ଣ {shop}, {city} ସହ କଥା ହେଉଛି?",
        "identity_retry": "କ୍ଷମା କରିବେ, ଏହା କ'ଣ {shop}?",
        "readback_intro": "Order ଥରେ confirm କରିନେଉଛି:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "ମୋଟ {total} ଟଙ୍କା। Confirm କରିବି କି?",
        "confirmed": "Order confirm ହୋଇଗଲା। ଧନ୍ୟବାଦ!",
        "repeat": "କ୍ଷମା କରିବେ, ଠିକ୍ ଶୁଣିପାରିଲି ନାହିଁ। ଆଉ ଥରେ କହିବେ କି?",
        "closing": "ଧନ୍ୟବାଦ, ଆପଣଙ୍କ ଦିନ ଶୁଭ ହେଉ!",
        "ask_order": "ଆଜି କ'ଣ ପଠାଇବି?",
        "line_added": "{name}, {qty} {unit}, ଠିକ୍ ଅଛି।",
    },
    "as-IN": {
        # Assamese verbs carry no gender, but the person classifier does: এজনী (a woman), এজন (a man).
        "opening": "নমস্কাৰ! মই Marico ৰ পৰা {agent} কৈছোঁ, ⟪এজনী|এজন⟫ AI assistant। এই call quality ৰ বাবে record কৰা "
                   "হৈছে। মই {shop}, {city} ৰ সৈতে কথা পাতিছোঁ নেকি?",
        "identity_retry": "ক্ষমা কৰিব, এইটো {shop} নেকি?",
        "readback_intro": "Order এবাৰ confirm কৰি লওঁ:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "মুঠ {total} টকা। Confirm কৰিম নেকি?",
        "confirmed": "Order confirm হ'ল। ধন্যবাদ!",
        "repeat": "ক্ষমা কৰিব, ভালদৰে শুনা নাপালোঁ। আকৌ এবাৰ ক'ব নেকি?",
        "closing": "ধন্যবাদ, আপোনাৰ দিনটো শুভ হওক!",
        "language_offer": "আমি Hindi বা English ত কথা পাতিব পাৰোঁনে?",
        "ask_order": "আজি কি পঠিয়াম?",
        "line_added": "{name}, {qty} {unit}, ঠিক আছে।",
    },
}

#: Selling units as spoken per language (Product_Master Selling_Unit -> word).
UNITS: dict[str, dict[str, str]] = {
    "hi-IN": {"piece": "पीस", "1-litre pack": "पैक", "5-litre pack": "पैक", "sachet": "sachet"},
    "en-IN": {"piece": "pieces", "1-litre pack": "packs", "5-litre pack": "packs", "sachet": "sachets"},
    "ta-IN": {"piece": "பீஸ்", "1-litre pack": "பாக்கெட்", "5-litre pack": "பாக்கெட்", "sachet": "sachet"},
}


def unit_word(language: str, selling_unit: str) -> str:
    """Spoken unit word for a SKU's selling unit in a language (English words elsewhere).

    Args:
        language: Language code.
        selling_unit: Product_Master Selling_Unit.

    Returns:
        The unit word.
    """
    return UNITS.get(language, UNITS["en-IN"]).get(selling_unit, selling_unit)


#: Gender marker inside a template: ``⟪feminine|masculine⟫``, e.g. "बोल ⟪रही|रहा⟫ हूँ".
#: Decision: an inline marker over two copies of every template, because only a few words per line change with
#: the speaker's gender (Hindi verb endings); one line per key keeps both voices' wording in step.
GENDER_MARKER = re.compile(r"⟪([^|⟫]*)\|([^⟫]*)⟫")


def render_gender(template: str, gender: str) -> str:
    """Resolve every ``⟪feminine|masculine⟫`` marker for the speaking voice's gender.

    Args:
        template: Template text, possibly with markers.
        gender: ``"female"`` or ``"male"`` (the active voice preset's gender).

    Returns:
        The text with each marker replaced by the matching form.
    """
    group = 2 if gender == "male" else 1
    return GENDER_MARKER.sub(lambda m: m.group(group), template)


def say(language: str, key: str, *, gender: str = "female", agent: str = "Sanchita", **values: object) -> str:
    """Render a template in a language, falling back to English when a key is missing there.

    Args:
        language: Language code such as ``"hi-IN"``.
        key: Template key.
        gender: The speaking voice's gender; selects the ``⟪f|m⟫`` forms (Hindi verbs agree with the speaker).
        agent: The agent's spoken name (from the active voice preset), available to templates as ``{agent}``.
        **values: Values computed by code (names, quantities, prices).

    Returns:
        The spoken line.
    """
    table = T.get(language, T["en-IN"])
    template = table.get(key) or T["en-IN"][key]
    return render_gender(template, gender).format(agent=agent, **values)


def has_template(language: str, key: str) -> bool:
    """True when the language has its own (non-fallback) template for ``key``.

    Args:
        language: Language code.
        key: Template key.

    Returns:
        Whether a native template exists.
    """
    return key in T.get(language, {})
