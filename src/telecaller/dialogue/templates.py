"""Spoken lines per language, written in native script with English product words in Latin script.

The LLM phrases only the conversational turns (questions, objections), under output rails.
Decision: every state-changing reply (line added, out of stock, read-back, callback, escalation) is a template filled
by code, over free LLM text, because those facts must be exact; templates add no latency and cannot hallucinate.

Coverage: the full set in Hindi, English and Tamil (the demo languages; Tamil is the largest non-Hindi group);
the opening (greeting, AI disclosure, recording notice, how to opt out, identity question), the opt-out
confirmation and acknowledgement, the silence re-prompts, read-back, confirmation, repeat request and closing in
all 11 languages (P0: every callable retailer hears these in its Preferred_Language). Missing keys fall back to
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
REQ: FR-03, CS05, C-1, C-3, E12, E31, E35, E36, E44, E58.
"""

from __future__ import annotations

import re

from telecaller.dialogue.phrasebook import PHRASES, UNIT_WORDS

#: Preferred_Language (sheet) -> language code (Sarvam codes; Odia is od-IN at Sarvam).
LANGUAGE_CODES = {"Hindi": "hi-IN", "English": "en-IN", "Tamil": "ta-IN", "Telugu": "te-IN", "Kannada": "kn-IN",
                  "Malayalam": "ml-IN", "Marathi": "mr-IN", "Gujarati": "gu-IN", "Bengali": "bn-IN",
                  "Odia": "od-IN", "Assamese": "as-IN"}

T: dict[str, dict[str, str]] = {
    "hi-IN": {
        "system_failure_text": "माफ़ कीजिए, अभी system में दिक्कत है। हमारे sales representative आपसे संपर्क करेंगे।",
        "abuse_handoff": "ठीक है, हमारे sales representative आपको call करेंगे। धन्यवाद।",
        # Live-call feedback: why-answers, catalogue and history answers, varied prompts, text channels.
        "ask_unit_2": "{name} {unit} में ही आता है, जैसे 12 या 24 {unit}। कितने भेजूँ?",
        "unit_proposed_check": "{qty} {unit}, ठीक है?",
        "sanity_confirm_guess": "{qty}? आप आमतौर पर {usual} लेते हैं, {guess} कहना था?",
        "dnc_confirm_yes": "मतलब आगे से कोई call नहीं, सही?",
        "why_qty": "पिछली बार {last} लिए थे, {days} दिन पहले; आप महीने में करीब {avg} बेचते हैं। इसलिए अगले "
                   "{horizon} दिन के लिए {qty} ठीक रहेंगे।",
        "why_qty_stock": "आप महीने में करीब {avg} बेचते हैं, और अंदाज़न {on_hand} अभी बचे होंगे। इसलिए अगले "
                         "{horizon} दिन के लिए {qty} ठीक रहेंगे।",
        "why_qty_capped": "ज़्यादा माल न फँसे, इसलिए पिछले order के डेढ़ गुना तक ही रखा।",
        "why_qty_yours": "{qty} आपने ही बताए थे; बदलना हो तो बता दीजिए।",
        "why_qty_none": "आपने यह पहले नहीं लिया, इसलिए शुरुआत के लिए छोटी quantity रखी।",
        "why_HISTORY_DUE_OTHER_CATEGORY": "आप {name} पहले भी लेते रहे हैं, और अब वो खत्म होने वाला होगा।",
        "why_PACK_TRADE_UP": "आप छोटा pack नियमित लेते हैं; बड़ा pack लेने से बार-बार order नहीं करना पड़ेगा।",
        "why_PREFERRED_BRAND_NEVER_BOUGHT": "{brand} आपका पसंदीदा brand है, पर {name} आपने अभी तक नहीं रखा।",
        "why_PEER_WHITE_SPACE": "आपके जैसी दुकानें {name} अच्छा बेचती हैं।",
        "why_LABEL_PREMISE_HOLDS": "आपकी दुकान पर इसकी माँग दिख रही है।",
        "why_DUE": "{name} आप नियमित लेते हैं और {days} दिन हो गए।",
        "catalog_answer": "अभी stock में हैं: {items}। इनमें से कुछ भेजूँ?",
        "catalog_none": "इस तरह का कोई product अभी stock में नहीं है। कुछ और चाहिए?",
        "last_orders": "आपके पिछले orders: {items}।",
        "last_orders_q": "आपके पिछले orders: {items}। इनमें से कुछ फिर से भेजूँ?",
        "last_order_item": "{date} को {name} के {qty}",
        "frustration": "माफ़ कीजिए, गलती मेरी है। अभी order में है: {lines}। क्या ठीक करूँ?",
        "frustration_empty": "माफ़ कीजिए, गलती मेरी है। अभी order में कुछ नहीं है। क्या भेजना है?",
        "personal_ack": "अरे, यह सुनकर अच्छा नहीं लगा, अपना ध्यान रखिए।",
        "off_topic": "माफ़ कीजिए, इसमें मैं मदद नहीं कर सक⟪ती|ता⟫, मैं सिर्फ़ Marico के orders देख⟪ती|ता⟫ हूँ।",
        "abuse_apology": "माफ़ कीजिए अगर मुझसे कोई गलती हुई। चाहें तो हमारे sales representative आपको call कर लें?",
        "abuse_close": "माफ़ कीजिए, अभी call यहीं रोक⟪ती|ता⟫ हूँ। धन्यवाद।",
        "kept_line": "ठीक है, {name} {qty} ही रहेंगे।",
        "cancel_check": "तो order भेज दूँ, या रहने दूँ?",
        "order_dropped": "ठीक है, order नहीं भेज ⟪रही|रहा⟫, कुछ नहीं जाएगा। धन्यवाद!",
        "anything_else_2": "और कुछ चाहिए?",
        "anything_else_3": "कुछ और जोड़ूँ?",
        "ask_order_2": "आज किस चीज़ की ज़रूरत है?",
        "callback_ask_time_2": "किस समय call करना ठीक रहेगा?",
        "decline_ack_2": "ठीक है।",
        "what_to_change_2": "बताइए, क्या ठीक करूँ?",
        "repeat_short_3": "माफ़ कीजिए, फिर से बोलेंगे?",
        "repeat_text": "माफ़ कीजिए, समझ नहीं ⟪पाई|पाया⟫। एक बार फिर लिखेंगे?",
        "repeat_2_text": "माफ़ कीजिए, थोड़ा साफ़ लिखेंगे? जैसे: Parachute 500 ml के 10।",
        "repeat_short_text": "माफ़ कीजिए, समझ नहीं ⟪पाई|पाया⟫।",
        "repeat_short_2_text": "माफ़ कीजिए, फिर से लिखेंगे?",
        "repeat_short_3_text": "माफ़ कीजिए, थोड़ा और बताएँगे?",
        "low_understanding_text": "माफ़ कीजिए, मैं ठीक से समझ नहीं ⟪पाई|पाया⟫। हमारे sales representative आपसे "
                                  "संपर्क करेंगे।",
        "who_am_i_text": "मैं {agent}, Marico ⟪की|का⟫ AI assistant; आपके Marico products के order के लिए message "
                         "किया है।",
        "text_greeting": "नमस्ते {shop}! मैं {agent}, Marico ⟪की|का⟫ AI assistant।",
        "text_purpose": "{name} शायद खत्म होने वाला होगा; पिछली बार {last} लिए थे, {days} दिन हो गए। {qty} {unit} "
                        "भेज दूँ?",
        "text_purpose_generic": "आज का order लेना है, क्या भेजूँ?",
        "text_opt_out": "ये messages नहीं चाहिए तो STOP लिखें।",
        "dnc_ack_text": "ठीक है, अब आपको ऐसे messages या calls नहीं आएँगे। धन्यवाद।",
        "dnc_confirm_text": "आगे से messages बिल्कुल न भेजूँ, या किसी और समय संपर्क करूँ?",
        # Review-driven additions: proactive offer, brand history (Part D), strict read-back, cancel, hold, credit.
        "purpose_offer": "{name} के {qty} {unit} भेज दूँ?",
        "offer_short": "{name} के {qty} {unit} भेज दूँ?",
        "suggest_intro": "एक छोटा suggestion:",
        "brand_history_same": "जी। आपने पिछली बार {lines} लिए थे। इस बार कितने भेजूँ?",
        "brand_history_each": "जी। {lines}। इस बार कितने भेजूँ?",
        "brand_line_same": "{pack} के {qty} {unit}",
        "brand_line_each": "{pack} पिछली बार {qty} {unit}",
        "who_am_i": "मैं {agent}, Marico ⟪की|का⟫ AI assistant; आपके Marico products के order के लिए call किया है।",
        "hold_ack": "जी, ज़रूर।",
        "readback_repeat": "Total {total} रुपये। Order confirm कर दूँ, हाँ या नहीं?",
        "order_cancelled": "ठीक है, order cancel कर दिया, कुछ नहीं भेजा जाएगा। क्या बाद में call करूँ?",
        "homophone_one": "{a} बोला?",
        "credit_refuse": "माफ़ कीजिए, credit या payment की शर्तें मैं तय नहीं कर सक⟪ती|ता⟫; हमारे sales representative "
                         "इस बारे में बताएँगे।",
        "which_line": "किसकी quantity बदलनी है: {options}?",
        "number_which": "{qty} किसके लिए: {options}?",
        "availability_yes": "जी, {name} stock में है। कितने {unit} भेजूँ?",
        "repeat_short": "माफ़ कीजिए, आवाज़ साफ़ नहीं आई।",
        "repeat_short_2": "माफ़ कीजिए, line थोड़ी खराब है।",
        "sanity_confirm_new": "{qty} {unit} बोला, सही है?",
        "skip_item": "माफ़ कीजिए, यह item अभी छोड़ देते हैं; हमारे sales representative इसके लिए call करेंगे।",
        "complaint_quote": "माफ़ कीजिए। हमारे record में {date} को {name} के {qty} {unit} गए थे।",
        "confirm_later": "ठीक है, अभी confirm नहीं कर⟪ती|ता⟫; {when} call करके confirm कर लेंगे। धन्यवाद!",
        "stock_changed": "माफ़ कीजिए, अभी stock बदल गया: {lines}।",
        "stock_changed_line": "{name} के अब {available} {unit} ही हैं",
        "stock_changed_gone": "{name} अब stock में नहीं है",
        "total_answer": "अभी तक का total {total} रुपये है।",
        "box_total": "मतलब {qty} {unit}, भेज दूँ?",
        "callback_default": "ठीक है, मैं {when} call करूँ⟪गी|गा⟫। धन्यवाद!",
        "what_to_change": "क्या बदलना है?",
        "add_more": "जी, बोलिए, और क्या जोड़ूँ?",
        # Silence ladder (E31): two re-prompts, then a callback and a polite close; gender only in "करूँगी/करूँगा".
        "silence_1": "हेलो? क्या आपको मेरी आवाज़ आ रही है?",
        "silence_2": "हेलो, क्या आप line पर हैं?",
        "purpose_retry": "क्या दो मिनट बात कर सकते हैं?",
        "silence_end": "लगता है अभी बात नहीं हो पा रही। मैं थोड़ी देर बाद फिर call करूँ⟪गी|गा⟫। धन्यवाद!",
        "intent_after_refusal": "पहले आपने मना किया था। तो क्या आज का order लिख लूँ?",
        "intent_after_refusal_line": "पहले आपने मना किया था। तो {name} के {qty} {unit} भेज दूँ?",
        "stock_full_check": "आपने बताया था कि {name} का stock भरा है। फिर भी {qty} {unit} भेज दूँ?",
        "repeat_all": "पिछली बार के हिसाब से: {lines}। यही भेज दूँ?",
        "repeat_all_oos": "{name} अभी stock में नहीं है।",
        "repeat_all_limited": "{name} के stock में {available} ही हैं।",
        "repeat_all_added": "ठीक है, ये {n} items लिख लिए।",
        "repeat_all_none": "पिछली बार वाले products अभी stock में नहीं हैं। आज क्या भेजना है?",
        "resume_offer": "पिछली call बीच में कट गई थी। तब order में था: {lines}। इसी से आगे बढ़ें?",
        "resume_done": "ठीक है, वो order वापस जोड़ दिया।",
        "resume_fresh": "ठीक है, नए सिरे से शुरू करते हैं।",
        "dnc_confirm": "आगे से call बिल्कुल न करूँ, या किसी और समय करूँ?",
        "continue_order": "आज का order ले लूँ?",
        "language_switched": "ठीक है, हिंदी में बात करते हैं।",
        # "बोल/बात कर ⟪रही|रहा⟫ हूँ" agree with the speaker; "record हो रही है" agrees with "call" and never changes.
        "opening": "नमस्ते! मैं Marico की ओर से {agent} बोल ⟪रही|रहा⟫ हूँ, एक AI assistant। यह call quality के लिए "
                   "record हो रही है; ऐसी calls नहीं चाहिए तो कभी भी बता दीजिए। क्या मैं {shop}, {city} से बात कर ⟪रही|रहा⟫ "
                   "हूँ?",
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
        "stock_limit": "{name} के stock में सिर्फ़ {available} {unit} हैं। कितने भेजूँ?",
        "sanity_confirm": "{qty} {unit}? आप आमतौर पर {usual} लेते हैं, सही है?",
        "ask_quantity": "{name} कितने {unit} चाहिए?",
        "ask_unit": "{name} का order {unit} में होता है। कितने {unit} भेजूँ?",
        "clarify_sku": "कौन सा चाहिए: {options}?",
        "measure_clarify": "{volume} litre के लिए 1 litre के {n_small} pack या 5 litre के {n_big} pack?",
        "homophone": "{a} बोला या {b}?",
        "vague_qty": "पिछली बार {last} लिए थे। इस बार ठीक कितने भेजूँ?",
        "new_value_check": "पहले {old} बोले थे। Total {new} कर दूँ, या {new} और?",
        "repeat": "माफ़ कीजिए, आवाज़ साफ़ नहीं आई। एक बार फिर बताएँगे?",
        "repeat_2": "माफ़ कीजिए, line थोड़ी खराब है। फिर से बोलेंगे?",
        "partial": "{name}, ठीक है। कितने {unit}?",
        "not_found": "{text} हमारे पास नहीं है। Marico के products में से कुछ चाहिए?",
        "recommend": "{name} भी खत्म होने वाला होगा, {days} दिन हो गए। {qty} भेज दूँ?",
        "cross_sell": "{name} भी रख लीजिए, इस पर {margin} रुपये margin है। {qty} भेज दूँ?",
        "cross_sell_new": "{name} try कीजिए, इस पर {margin} रुपये margin है। {qty} भेज दूँ?",
        "readback_intro": "Order एक बार confirm कर लूँ:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "Total {total} रुपये। Confirm कर दूँ?",
        "confirmed": "Order confirm हो गया। धन्यवाद!",
        "changed": "ठीक है, बदल दिया।",
        "decline_ack": "कोई बात नहीं।",
        "callback_offer": "कोई बात नहीं। बाद में call करूँ, तो कौन सा समय ठीक रहेगा?",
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
        "system_failure_text": "Sorry, our system has a problem right now. Our sales representative will contact you.",
        "abuse_handoff": "Okay, our sales representative will call you. Thank you.",
        # Live-call feedback: why-answers, catalogue and history answers, varied prompts, text channels.
        "ask_unit_2": "{name} comes in single {unit}, like 12 or 24. How many should I send?",
        "unit_proposed_check": "{qty} {unit}, right?",
        "sanity_confirm_guess": "{qty}? You usually take {usual}. Did you mean {guess}?",
        "dnc_confirm_yes": "So no more calls at all, right?",
        "why_qty": "You took {last} last time, {days} days ago, and sell about {avg} a month. So {qty} covers the "
                   "next {horizon} days.",
        "why_qty_stock": "You sell about {avg} a month and probably have about {on_hand} left. So {qty} covers the "
                         "next {horizon} days.",
        "why_qty_capped": "I kept it within one and a half times your last order, so stock doesn't pile up.",
        "why_qty_yours": "You asked for {qty}; tell me if you want to change it.",
        "why_qty_none": "You haven't bought this before, so I kept a small starting quantity.",
        "why_HISTORY_DUE_OTHER_CATEGORY": "You've bought {name} before, and it's probably running low now.",
        "why_PACK_TRADE_UP": "You buy the smaller pack regularly; the bigger pack means fewer reorders.",
        "why_PREFERRED_BRAND_NEVER_BOUGHT": "{brand} is a brand you prefer, and you haven't stocked {name} yet.",
        "why_PEER_WHITE_SPACE": "Shops like yours sell {name} well.",
        "why_LABEL_PREMISE_HOLDS": "There is demand for it at shops like yours.",
        "why_DUE": "You buy {name} regularly and it's been {days} days.",
        "catalog_answer": "In stock right now: {items}. Shall I send any of these?",
        "catalog_none": "Nothing like that is in stock right now. Anything else?",
        "last_orders": "Your recent orders: {items}.",
        "last_orders_q": "Your recent orders: {items}. Shall I send any of these again?",
        "last_order_item": "{name}, {qty} on {date}",
        "frustration": "Sorry, my mistake. Right now the order has {lines}. What should I fix?",
        "frustration_empty": "Sorry, my mistake. The order is empty right now. What should I send?",
        "personal_ack": "Oh, I'm sorry to hear that. Please take care.",
        "off_topic": "Sorry, I can't help with that; I only handle Marico orders.",
        "abuse_apology": "I'm sorry if I upset you. Would you like our sales representative to call you instead?",
        "abuse_close": "I'm sorry, I'll end the call here. Thank you.",
        "kept_line": "Okay, {name} stays at {qty}.",
        "cancel_check": "So shall I place the order, or leave it?",
        "order_dropped": "Okay, I won't place the order; nothing will be sent. Thank you!",
        "anything_else_2": "Anything more?",
        "anything_else_3": "Should I add anything?",
        "ask_order_2": "What do you need today?",
        "callback_ask_time_2": "What time works for a call?",
        "decline_ack_2": "Okay.",
        "what_to_change_2": "Tell me, what should I fix?",
        "repeat_short_3": "Sorry, could you say that again?",
        "repeat_text": "Sorry, I didn't get that. Could you type it again?",
        "repeat_2_text": "Sorry, could you write it more simply? For example: Parachute 500 ml, 10.",
        "repeat_short_text": "Sorry, I didn't get that.",
        "repeat_short_2_text": "Sorry, could you write that again?",
        "repeat_short_3_text": "Sorry, could you tell me a little more?",
        "low_understanding_text": "Sorry, I couldn't follow that. Our sales representative will contact you.",
        "who_am_i_text": "I'm {agent}, Marico's AI assistant; I'm messaging you about your Marico order.",
        "text_greeting": "Hello {shop}! I'm {agent}, Marico's AI assistant.",
        "text_purpose": "Your {name} may be running low: you took {last}, {days} days ago. Shall I send {qty} {unit}?",
        "text_purpose_generic": "I can take today's order. What should I send?",
        "text_opt_out": "Reply STOP to opt out.",
        "dnc_ack_text": "Done, you won't get these messages or calls again. Thank you.",
        "dnc_confirm_text": "Should I stop messaging you altogether, or get in touch at another time?",
        "purpose_offer": "Shall I send {qty} {unit} of {name}?",
        "offer_short": "Shall I send {qty} {unit} of {name}?",
        "suggest_intro": "One quick suggestion:",
        "brand_history_same": "Sure. Last time you took {lines}. How many this time?",
        "brand_history_each": "Sure. {lines}. How many this time?",
        "brand_line_same": "{qty} {unit} of {pack}",
        "brand_line_each": "{pack}: {qty} {unit} last time",
        "who_am_i": "I'm {agent}, Marico's AI assistant, calling about your Marico product order.",
        "hold_ack": "Sure, take your time.",
        "readback_repeat": "The total is {total} rupees. Shall I confirm the order, yes or no?",
        "order_cancelled": "Okay, I've cancelled the order; nothing will be sent. Shall I call you later?",
        "homophone_one": "Did you say {a}?",
        "credit_refuse": "Sorry, I can't decide credit or payment terms; our sales representative will tell you "
                         "about that.",
        "which_line": "Which item should I change: {options}?",
        "number_which": "Is {qty} for {options}?",
        "availability_yes": "Yes, {name} is in stock. How many {unit} shall I send?",
        "repeat_short": "Sorry, I didn't catch that.",
        "repeat_short_2": "Sorry, the line is a little unclear.",
        "sanity_confirm_new": "You said {qty} {unit}, is that right?",
        "skip_item": "Sorry, let's leave this item for now; our sales representative will call you about it.",
        "complaint_quote": "I'm sorry. Our record shows {qty} {unit} of {name} sent on {date}.",
        "confirm_later": "Okay, I won't confirm it now; I'll call {when} to confirm. Thank you!",
        "stock_changed": "Sorry, the stock just changed: {lines}.",
        "stock_changed_line": "{name} now has only {available} {unit}",
        "stock_changed_gone": "{name} is now out of stock",
        "total_answer": "The total so far is {total} rupees.",
        "box_total": "So {qty} {unit}; shall I send that?",
        "callback_default": "Okay, I'll call {when}. Thank you!",
        "what_to_change": "What should I change?",
        "add_more": "Sure, what else shall I add?",
        "silence_1": "Hello? Can you hear me?",
        "silence_2": "Hello, are you still on the line?",
        "purpose_retry": "Can we talk for two minutes?",
        "silence_end": "It seems we can't talk right now. I'll call back a little later. Thank you!",
        "intent_after_refusal": "Earlier you said no. So shall I take today's order?",
        "intent_after_refusal_line": "Earlier you said no. So shall I send {qty} {unit} of {name}?",
        "stock_full_check": "You mentioned {name} is well stocked. Shall I still send {qty} {unit}?",
        "repeat_all": "Going by your last orders: {lines}. Shall I send these?",
        "repeat_all_oos": "{name} is out of stock right now.",
        "repeat_all_limited": "Only {available} of {name} are in stock.",
        "repeat_all_added": "Okay, I've added those {n} items.",
        "repeat_all_none": "The products from your last orders are out of stock right now. What would you like today?",
        "resume_offer": "Our last call got cut off. The order then had: {lines}. Shall we continue with it?",
        "resume_done": "Okay, I've put that order back.",
        "resume_fresh": "Okay, let's start afresh.",
        "dnc_confirm": "Should I stop calling you altogether, or call at another time?",
        "continue_order": "Shall I take today's order?",
        "language_switched": "Sure, let's continue in English.",
        "opening": "Hello! This is {agent}, an AI assistant calling from Marico. This call is recorded for quality; "
                   "if you'd rather not get these calls, just tell me at any time. Am I speaking with {shop}, {city}?",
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
        "stock_limit": "Only {available} {unit} of {name} are in stock. How many should I send?",
        "sanity_confirm": "{qty} {unit}? You usually take {usual}. Is that right?",
        "ask_quantity": "How many {unit} of {name}?",
        "ask_unit": "{name} is ordered in {unit}. How many {unit} should I send?",
        "clarify_sku": "Which one: {options}?",
        "measure_clarify": "For {volume} litres: {n_small} packs of 1 litre, or {n_big} packs of 5 litres?",
        "homophone": "Did you say {a} or {b}?",
        "vague_qty": "Last time you took {last}. Exactly how many this time?",
        "new_value_check": "You said {old} earlier. Make it {new} in total, or {new} more?",
        "repeat": "Sorry, I couldn't hear that clearly. Could you say it again?",
        "repeat_2": "Sorry, the line is a bit unclear. Could you repeat that?",
        "partial": "{name}, okay. How many {unit}?",
        "not_found": "We don't have {text}. Would you like any Marico product?",
        "recommend": "{name} may be running low too, it's been {days} days. Shall I send {qty}?",
        "cross_sell": "Add {name} too, it gives you {margin} rupees margin. Shall I send {qty}?",
        "cross_sell_new": "Try {name}, it gives you {margin} rupees margin. Shall I send {qty}?",
        "readback_intro": "Let me confirm the order:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "Total {total} rupees. Shall I confirm?",
        "confirmed": "Your order is confirmed. Thank you!",
        "changed": "Okay, changed.",
        "decline_ack": "No problem.",
        "callback_offer": "No problem. If I call back later, what time would suit you?",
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
        "system_failure_text": "மன்னிக்கவும், இப்போது system-இல் பிரச்சனை. எங்கள் sales representative உங்களைத் தொடர்புகொள்வார்.",
        "abuse_handoff": "சரி, எங்கள் sales representative உங்களை அழைப்பார். நன்றி.",
        # Live-call feedback: why-answers, catalogue and history answers, varied prompts, text channels.
        "ask_unit_2": "{name} {unit} ஆகத்தான் வரும், உதாரணமா 12 அல்லது 24. எத்தனை அனுப்பட்டும்?",
        "unit_proposed_check": "{qty} {unit}, சரியா?",
        "sanity_confirm_guess": "{qty}-ஆ? வழக்கமாக {usual} வாங்குவீர்கள், {guess} என்று சொன்னீர்களா?",
        "dnc_confirm_yes": "அப்படியென்றால் இனி call வேண்டாம், சரியா?",
        "why_qty": "போன முறை {last}, {days} நாள் முன்பு வாங்கினீர்கள்; மாதம் சுமார் {avg} விற்கிறீர்கள். அதனால் "
                   "அடுத்த {horizon} நாளுக்கு {qty} சரியாக இருக்கும்.",
        "why_qty_stock": "மாதம் சுமார் {avg} விற்கிறீர்கள், இப்போது சுமார் {on_hand} இருக்கலாம். அதனால் அடுத்த "
                         "{horizon} நாளுக்கு {qty} சரியாக இருக்கும்.",
        "why_qty_capped": "stock தேங்காமல் இருக்க, போன order-இன் ஒன்றரை மடங்குக்குள் வைத்தேன்.",
        "why_qty_yours": "{qty} நீங்கள் தான் சொன்னீர்கள்; மாற்ற வேண்டுமா சொல்லுங்கள்.",
        "why_qty_none": "இதை நீங்கள் முன்பு வாங்கவில்லை, அதனால் சிறிய அளவில் தொடங்கினேன்.",
        "why_HISTORY_DUE_OTHER_CATEGORY": "நீங்கள் {name} முன்பும் வாங்கியிருக்கிறீர்கள், இப்போது தீர்ந்திருக்கலாம்.",
        "why_PACK_TRADE_UP": "சின்ன pack-ஐ தொடர்ந்து வாங்குகிறீர்கள்; பெரிய pack என்றால் அடிக்கடி order தேவையில்லை.",
        "why_PREFERRED_BRAND_NEVER_BOUGHT": "{brand} உங்களுக்குப் பிடித்த brand, ஆனால் {name} இன்னும் வைக்கவில்லை.",
        "why_PEER_WHITE_SPACE": "உங்களைப் போன்ற கடைகளில் {name} நன்றாக விற்கிறது.",
        "why_LABEL_PREMISE_HOLDS": "உங்களைப் போன்ற கடைகளில் இதற்கு தேவை இருக்கிறது.",
        "why_DUE": "{name} நீங்கள் தொடர்ந்து வாங்குகிறீர்கள், {days} நாள் ஆகிறது.",
        "catalog_answer": "இப்போது stock-இல் உள்ளவை: {items}. இதில் ஏதாவது அனுப்பட்டுமா?",
        "catalog_none": "அதுபோல எதுவும் இப்போது stock-இல் இல்லை. வேறு ஏதாவது வேண்டுமா?",
        "last_orders": "உங்கள் சமீபத்திய orders: {items}.",
        "last_orders_q": "உங்கள் சமீபத்திய orders: {items}. இதில் ஏதாவது மறுபடி அனுப்பட்டுமா?",
        "last_order_item": "{date} அன்று {name} {qty}",
        "frustration": "மன்னிக்கவும், என் தவறு. இப்போது order-இல்: {lines}. எதை சரி செய்யட்டும்?",
        "frustration_empty": "மன்னிக்கவும், என் தவறு. இப்போது order-இல் எதுவும் இல்லை. என்ன அனுப்பட்டும்?",
        "personal_ack": "அச்சச்சோ, கேட்க வருத்தமாக இருக்கிறது. உடம்பைப் பார்த்துக்கொள்ளுங்கள்.",
        "off_topic": "மன்னிக்கவும், அதில் உதவ முடியாது; நான் Marico order-களை மட்டும் பார்க்கிறேன்.",
        "abuse_apology": "ஏதாவது தவறு நடந்திருந்தால் மன்னிக்கவும். எங்கள் sales representative உங்களை அழைக்கட்டுமா?",
        "abuse_close": "மன்னிக்கவும், இப்போது call-ஐ முடிக்கிறேன். நன்றி.",
        "kept_line": "சரி, {name} {qty} ஆகவே இருக்கும்.",
        "cancel_check": "அப்படியென்றால் order அனுப்பட்டுமா, வேண்டாமா?",
        "order_dropped": "சரி, order அனுப்பவில்லை, எதுவும் வராது. நன்றி!",
        "anything_else_2": "இன்னும் ஏதாவது வேண்டுமா?",
        "anything_else_3": "வேறு ஏதாவது சேர்க்கட்டுமா?",
        "ask_order_2": "இன்று என்ன தேவை?",
        "callback_ask_time_2": "எந்த நேரம் call செய்தால் சரியாக இருக்கும்?",
        "decline_ack_2": "சரி.",
        "what_to_change_2": "சொல்லுங்கள், எதை சரி செய்யட்டும்?",
        "repeat_short_3": "மன்னிக்கவும், மீண்டும் சொல்வீர்களா?",
        "repeat_text": "மன்னிக்கவும், புரியவில்லை. மீண்டும் எழுத முடியுமா?",
        "repeat_2_text": "மன்னிக்கவும், கொஞ்சம் தெளிவாக எழுதுவீர்களா? உதாரணம்: Parachute 500 ml, 10.",
        "repeat_short_text": "மன்னிக்கவும், புரியவில்லை.",
        "repeat_short_2_text": "மன்னிக்கவும், மீண்டும் எழுதுவீர்களா?",
        "repeat_short_3_text": "மன்னிக்கவும், இன்னும் கொஞ்சம் சொல்வீர்களா?",
        "low_understanding_text": "மன்னிக்கவும், எனக்குப் புரியவில்லை. எங்கள் sales representative உங்களைத் "
                                  "தொடர்புகொள்வார்.",
        "who_am_i_text": "நான் {agent}, Marico-வின் AI assistant; உங்கள் Marico order பற்றி message செய்கிறேன்.",
        "text_greeting": "வணக்கம் {shop}! நான் {agent}, Marico-வின் AI assistant.",
        "text_purpose": "{name} தீர்ந்திருக்கலாம்; போன முறை {last} வாங்கினீர்கள், {days} நாள் ஆகிறது. {qty} {unit} "
                        "அனுப்பட்டுமா?",
        "text_purpose_generic": "இன்றைய order எடுக்கலாமா? என்ன அனுப்பட்டும்?",
        "text_opt_out": "இந்த messages வேண்டாம் என்றால் STOP என்று பதில் அனுப்புங்கள்.",
        "dnc_ack_text": "சரி, இனி இந்த messages அல்லது call வராது. நன்றி.",
        "dnc_confirm_text": "இனி messages அனுப்பவே வேண்டாமா, அல்லது வேறு நேரத்தில் தொடர்புகொள்ளட்டுமா?",
        "purpose_offer": "{name} {qty} {unit} அனுப்பட்டுமா?",
        "offer_short": "{name} {qty} {unit} அனுப்பட்டுமா?",
        "suggest_intro": "ஒரு சின்ன suggestion:",
        "brand_history_same": "சரி. போன முறை {lines} வாங்கினீர்கள். இந்த முறை எவ்வளவு அனுப்பட்டும்?",
        "brand_history_each": "சரி. {lines}. இந்த முறை எவ்வளவு அனுப்பட்டும்?",
        "brand_line_same": "{pack} {qty} {unit}",
        "brand_line_each": "{pack} போன முறை {qty} {unit}",
        "who_am_i": "நான் {agent}, Marico-வின் AI assistant; உங்கள் Marico products order-க்காக call செய்தேன்.",
        "hold_ack": "சரி, காத்திருக்கிறேன்.",
        "readback_repeat": "மொத்தம் {total} ரூபாய். Order confirm செய்யட்டுமா, ஆமா இல்லையா?",
        "order_cancelled": "சரி, order cancel செய்தேன்; எதுவும் அனுப்பப்படாது. பிறகு call செய்யட்டுமா?",
        "homophone_one": "{a} என்றீர்களா?",
        "credit_refuse": "மன்னிக்கவும், credit அல்லது payment விதிமுறைகளை என்னால் முடிவு செய்ய முடியாது; எங்கள் sales "
                         "representative சொல்வார்.",
        "which_line": "எதன் அளவை மாற்ற வேண்டும்: {options}?",
        "number_which": "{qty} எதற்கு: {options}?",
        "availability_yes": "ஆமா, {name} stock-இல் இருக்கிறது. எத்தனை {unit} அனுப்பட்டும்?",
        "repeat_short": "மன்னிக்கவும், சரியாகக் கேட்கவில்லை.",
        "repeat_short_2": "மன்னிக்கவும், line கொஞ்சம் சரியில்லை.",
        "sanity_confirm_new": "{qty} {unit} என்றீர்களா, சரியா?",
        "skip_item": "மன்னிக்கவும், இந்த item-ஐ இப்போது விட்டுவிடலாம்; எங்கள் sales representative இதற்காக அழைப்பார்.",
        "complaint_quote": "மன்னிக்கவும். எங்கள் record-ல் {date} அன்று {name} {qty} {unit} அனுப்பப்பட்டது.",
        "confirm_later": "சரி, இப்போது confirm செய்யவில்லை; {when} call செய்து confirm செய்கிறோம். நன்றி!",
        "stock_changed": "மன்னிக்கவும், stock இப்போது மாறிவிட்டது: {lines}.",
        "stock_changed_line": "{name} இப்போது {available} {unit} மட்டுமே",
        "stock_changed_gone": "{name} இப்போது stock-இல் இல்லை",
        "total_answer": "இதுவரை மொத்தம் {total} ரூபாய்.",
        "box_total": "அப்படியென்றால் {qty} {unit}, அனுப்பட்டுமா?",
        "callback_default": "சரி, {when} call செய்கிறேன். நன்றி!",
        "what_to_change": "என்ன மாற்ற வேண்டும்?",
        "add_more": "சரி, வேறு என்ன சேர்க்கட்டும்?",
        "silence_1": "ஹலோ? என் குரல் கேட்கிறதா?",
        "silence_2": "ஹலோ, line-இல் இருக்கிறீர்களா?",
        "purpose_retry": "இரண்டு நிமிடம் பேசலாமா?",
        "silence_end": "இப்போது பேச முடியவில்லை போலிருக்கிறது. சிறிது நேரம் கழித்து மீண்டும் call செய்கிறேன். நன்றி!",
        "intent_after_refusal": "முன்பு வேண்டாம் என்றீர்கள். அப்போ இன்றைய order எடுக்கட்டுமா?",
        "intent_after_refusal_line": "முன்பு வேண்டாம் என்றீர்கள். அப்போ {name} {qty} {unit} அனுப்பட்டுமா?",
        "stock_full_check": "{name} stock நிறைய இருக்கிறது என்றீர்கள். இருந்தாலும் {qty} {unit} அனுப்பட்டுமா?",
        "repeat_all": "போன முறைப்படி: {lines}. இதையே அனுப்பட்டுமா?",
        "repeat_all_oos": "{name} இப்போது stock-இல் இல்லை.",
        "repeat_all_limited": "{name} stock-இல் {available} மட்டுமே உள்ளது.",
        "repeat_all_added": "சரி, இந்த {n} items சேர்த்துவிட்டேன்.",
        "repeat_all_none": "போன முறை வாங்கிய பொருட்கள் இப்போது stock-இல் இல்லை. இன்று என்ன அனுப்பட்டும்?",
        "resume_offer": "போன call இடையில் துண்டிக்கப்பட்டது. அப்போது order-இல் இருந்தது: {lines}. அதிலிருந்தே "
                        "தொடரலாமா?",
        "resume_done": "சரி, அந்த order-ஐ மீண்டும் சேர்த்துவிட்டேன்.",
        "resume_fresh": "சரி, புதிதாகத் தொடங்கலாம்.",
        "dnc_confirm": "இனி call செய்யவே வேண்டாமா, அல்லது வேறு நேரத்தில் செய்யட்டுமா?",
        "continue_order": "இன்றைய order எடுக்கட்டுமா?",
        "language_switched": "சரி, தமிழில் பேசலாம்.",
        # Tamil first-person verbs (-ஏன்) carry no gender, so Tamil lines need no ⟪f|m⟫ marker.
        "opening": "வணக்கம்! நான் Marico-விலிருந்து {agent} பேசுகிறேன், ஒரு AI assistant. இந்த call quality-க்காக "
                   "record செய்யப்படுகிறது; இதுபோன்ற call வேண்டாம் என்றால் எப்போது வேண்டுமானாலும் சொல்லுங்கள். நான் {shop}, "
                   "{city}-உடன் பேசுகிறேனா?",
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
        "stock_limit": "{name} stock-இல் {available} {unit} மட்டுமே உள்ளது. எத்தனை அனுப்பட்டும்?",
        "sanity_confirm": "{qty} {unit}-ஆ? வழக்கமாக {usual} வாங்குவீர்கள், சரியா?",
        "ask_quantity": "{name} எத்தனை {unit} வேண்டும்?",
        "ask_unit": "{name} {unit} கணக்கில் தான் order ஆகும். எத்தனை {unit} அனுப்பட்டும்?",
        "clarify_sku": "எது வேண்டும்: {options}?",
        "measure_clarify": "{volume} litre-க்கு 1 litre {n_small} pack-ஆ, 5 litre {n_big} pack-ஆ?",
        "homophone": "{a} என்றீர்களா, {b} என்றீர்களா?",
        "vague_qty": "போன முறை {last} வாங்கினீர்கள். இந்த முறை சரியாக எத்தனை அனுப்பட்டும்?",
        "new_value_check": "முன்பு {old} என்றீர்கள். மொத்தம் {new} ஆக்கட்டுமா, அல்லது இன்னும் {new}?",
        "repeat": "மன்னிக்கவும், சரியாகக் கேட்கவில்லை. மீண்டும் சொல்ல முடியுமா?",
        "repeat_2": "மன்னிக்கவும், line சரியில்லை. இன்னொரு முறை சொல்லுங்கள்?",
        "partial": "{name}, சரி. எத்தனை {unit}?",
        "not_found": "{text} எங்களிடம் இல்லை. Marico பொருட்களில் ஏதாவது வேண்டுமா?",
        "recommend": "{name}-உம் தீர்ந்திருக்கலாம், {days} நாள் ஆகிறது. {qty} அனுப்பட்டுமா?",
        "cross_sell": "{name}-உம் வைத்துக்கொள்ளுங்கள், இதில் {margin} ரூபாய் margin. {qty} அனுப்பட்டுமா?",
        "cross_sell_new": "{name} முயற்சி செய்யுங்கள், இதில் {margin} ரூபாய் margin. {qty} அனுப்பட்டுமா?",
        "readback_intro": "Order-ஐ ஒருமுறை சரிபார்க்கிறேன்:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "மொத்தம் {total} ரூபாய். Confirm செய்யட்டுமா?",
        "confirmed": "Order confirm ஆகிவிட்டது. நன்றி!",
        "changed": "சரி, மாற்றிவிட்டேன்.",
        "decline_ack": "பரவாயில்லை.",
        "callback_offer": "பரவாயில்லை. பிறகு call செய்தால், எந்த நேரம் வசதி?",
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
                   "అవుతోంది; ఇలాంటి calls వద్దనుకుంటే ఎప్పుడైనా చెప్పండి. నేను {shop}, {city} తో మాట్లాడుతున్నానా?",
        "identity_retry": "క్షమించండి, ఇది {shop} నా?",
        "readback_intro": "Order ఒకసారి confirm చేసుకుంటాను:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "మొత్తం {total} రూపాయలు. Confirm చేయమంటారా?",
        "confirmed": "Order confirm అయింది. ధన్యవాదాలు!",
        "repeat": "క్షమించండి, సరిగ్గా వినిపించలేదు. మళ్ళీ చెప్పగలరా?",
        "closing": "ధన్యవాదాలు, మీ రోజు శుభంగా ఉండాలి!",
        "ask_order": "ఈరోజు ఏమి పంపమంటారు?",
        "line_added": "{name}, {qty} {unit}, సరే.",
        "dnc_confirm": "ఇకపై మీకు call చేయవద్దా, సరిగ్గా అర్థం చేసుకున్నానా?",
        "dnc_ack": "అర్థమైంది. ఇకపై మీకు call చేయము. ధన్యవాదాలు.",
        "silence_1": "హలో? నా మాట వినిపిస్తోందా?",
        "silence_2": "హలో, line లో ఉన్నారా?",
        "silence_end": "ఇప్పుడు మాట్లాడటం కుదరడం లేదు అనిపిస్తోంది. కాసేపట్లో మళ్ళీ call చేస్తాను. ధన్యవాదాలు!",
    },
    "kn-IN": {
        # Kannada verbs here are gender-neutral, but the person classifier is not: ಒಬ್ಬಳು (a woman), ಒಬ್ಬ (a man).
        "opening": "ನಮಸ್ಕಾರ! ನಾನು Marico ಕಡೆಯಿಂದ {agent} ಮಾತನಾಡುತ್ತಿದ್ದೇನೆ, ⟪ಒಬ್ಬಳು|ಒಬ್ಬ⟫ AI assistant. ಈ call quality "
                   "ಗಾಗಿ record ಆಗುತ್ತಿದೆ; ಇಂತಹ calls ಬೇಡವಾದರೆ ಯಾವಾಗ ಬೇಕಾದರೂ ಹೇಳಿ. ನಾನು {shop}, {city} ಜೊತೆ "
                   "ಮಾತನಾಡುತ್ತಿದ್ದೇನೆಯೇ?",
        "identity_retry": "ಕ್ಷಮಿಸಿ, ಇದು {shop} ಅಲ್ಲವೇ?",
        "readback_intro": "Order ಅನ್ನು ಒಮ್ಮೆ confirm ಮಾಡಿಕೊಳ್ಳುತ್ತೇನೆ:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "ಒಟ್ಟು {total} ರೂಪಾಯಿ. Confirm ಮಾಡಲೇ?",
        "confirmed": "Order confirm ಆಯಿತು. ಧನ್ಯವಾದಗಳು!",
        "repeat": "ಕ್ಷಮಿಸಿ, ಸರಿಯಾಗಿ ಕೇಳಿಸಲಿಲ್ಲ. ಮತ್ತೊಮ್ಮೆ ಹೇಳುವಿರಾ?",
        "closing": "ಧನ್ಯವಾದಗಳು, ನಿಮ್ಮ ದಿನ ಶುಭವಾಗಲಿ!",
        "ask_order": "ಇವತ್ತು ಏನು ಕಳುಹಿಸಲಿ?",
        "line_added": "{name}, {qty} {unit}, ಸರಿ.",
        "dnc_confirm": "ಇನ್ನು ಮುಂದೆ call ಮಾಡಬಾರದೇ, ಸರಿಯಾಗಿ ಅರ್ಥಮಾಡಿಕೊಂಡೆನೇ?",
        "dnc_ack": "ಅರ್ಥವಾಯಿತು. ಇನ್ನು ಮುಂದೆ ನಿಮಗೆ call ಮಾಡುವುದಿಲ್ಲ. ಧನ್ಯವಾದಗಳು.",
        "silence_1": "ಹಲೋ? ನನ್ನ ಧ್ವನಿ ಕೇಳಿಸುತ್ತಿದೆಯೇ?",
        "silence_2": "ಹಲೋ, line ನಲ್ಲಿ ಇದ್ದೀರಾ?",
        "silence_end": "ಈಗ ಮಾತನಾಡಲು ಆಗುತ್ತಿಲ್ಲ ಅನಿಸುತ್ತದೆ. ಸ್ವಲ್ಪ ಸಮಯದ ನಂತರ ಮತ್ತೆ call ಮಾಡುತ್ತೇನೆ. ಧನ್ಯವಾದಗಳು!",
    },
    "ml-IN": {
        "opening": "നമസ്കാരം! ഞാൻ Marico-യിൽ നിന്ന് {agent} ആണ് സംസാരിക്കുന്നത്, ഒരു AI assistant. ഈ call quality-ക്കായി "
                   "record ചെയ്യുന്നുണ്ട്; ഇത്തരം calls വേണ്ടെങ്കിൽ എപ്പോൾ വേണമെങ്കിലും പറയാം. ഞാൻ {shop}, {city}-യുമായാണോ "
                   "സംസാരിക്കുന്നത്?",
        "identity_retry": "ക്ഷമിക്കണം, ഇത് {shop} ആണോ?",
        "readback_intro": "Order ഒന്ന് confirm ചെയ്യട്ടെ:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "ആകെ {total} രൂപ. Confirm ചെയ്യട്ടെ?",
        "confirmed": "Order confirm ആയി. നന്ദി!",
        "repeat": "ക്ഷമിക്കണം, ശരിയായി കേട്ടില്ല. ഒന്നുകൂടി പറയാമോ?",
        "closing": "നന്ദി, നല്ല ദിവസം ആശംസിക്കുന്നു!",
        "ask_order": "ഇന്ന് എന്താണ് അയയ്ക്കേണ്ടത്?",
        "line_added": "{name}, {qty} {unit}, ശരി.",
        "dnc_confirm": "ഇനി call ചെയ്യരുത് എന്നാണോ, ഞാൻ ശരിയായി മനസ്സിലാക്കിയോ?",
        "dnc_ack": "മനസ്സിലായി. ഇനി നിങ്ങളെ call ചെയ്യില്ല. നന്ദി.",
        "silence_1": "ഹലോ? എന്റെ ശബ്ദം കേൾക്കുന്നുണ്ടോ?",
        "silence_2": "ഹലോ, line-ൽ ഉണ്ടോ?",
        "silence_end": "ഇപ്പോൾ സംസാരിക്കാൻ കഴിയുന്നില്ലെന്ന് തോന്നുന്നു. കുറച്ചു കഴിഞ്ഞ് വീണ്ടും call ചെയ്യാം. നന്ദി!",
    },
    "mr-IN": {
        # "बोलत आहे" is gender-neutral; the first-person present "करते/करतो" is not, so it carries a marker.
        "opening": "नमस्कार! मी Marico कडून {agent} बोलत आहे, एक AI assistant. हा call quality साठी record होत आहे; "
                   "असे calls नको असतील तर कधीही सांगा. मी {shop}, {city} शी बोलत आहे का?",
        "identity_retry": "माफ करा, हे {shop} आहे का?",
        "readback_intro": "Order एकदा confirm कर⟪ते|तो⟫:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "एकूण {total} रुपये. Confirm करू का?",
        "confirmed": "Order confirm झाला. धन्यवाद!",
        "repeat": "माफ करा, नीट ऐकू आलं नाही. पुन्हा सांगाल का?",
        "closing": "धन्यवाद, तुमचा दिवस शुभ जावो!",
        "ask_order": "आज काय पाठवू?",
        "line_added": "{name}, {qty} {unit}, ठीक आहे.",
        "dnc_confirm": "यापुढे call करू नये, बरोबर समजलं का?",
        "dnc_ack": "समजलं. यापुढे तुम्हाला call करणार नाही. धन्यवाद.",
        "silence_1": "हॅलो? माझा आवाज ऐकू येतोय का?",
        "silence_2": "हॅलो, तुम्ही line वर आहात का?",
        "silence_end": "आत्ता बोलणं होत नाहीये असं दिसतंय. थोड्या वेळाने पुन्हा call करेन. धन्यवाद!",
    },
    "gu-IN": {
        # "record થઈ રહ્યો છે" agrees with "call" (unchanged); "વાત કરી ⟪રહી|રહ્યો⟫ છું" agrees with the speaker.
        "opening": "નમસ્તે! હું Marico તરફથી {agent} બોલું છું, એક AI assistant. આ call quality માટે record થઈ રહ્યો "
                   "છે; આવા calls ન જોઈતા હોય તો ક્યારેય પણ કહી દેજો. શું હું {shop}, {city} સાથે વાત કરી ⟪રહી|રહ્યો⟫ છું?",
        "identity_retry": "માફ કરશો, શું આ {shop} છે?",
        "readback_intro": "Order એક વાર confirm કરી લઉં:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "કુલ {total} રૂપિયા. Confirm કરું?",
        "confirmed": "Order confirm થઈ ગયો. આભાર!",
        "repeat": "માફ કરશો, બરાબર સંભળાયું નહીં. ફરીથી કહેશો?",
        "closing": "આભાર, તમારો દિવસ શુભ રહે!",
        "ask_order": "આજે શું મોકલું?",
        "line_added": "{name}, {qty} {unit}, બરાબર.",
        "dnc_confirm": "હવે પછી call ન કરીએ, બરાબર સમજ્યું?",
        "dnc_ack": "સમજાઈ ગયું. હવે પછી તમને call નહીં કરીએ. આભાર.",
        "silence_1": "હેલો? મારો અવાજ સંભળાય છે?",
        "silence_2": "હેલો, તમે line પર છો?",
        "silence_end": "અત્યારે વાત થઈ શકતી નથી એવું લાગે છે. થોડી વાર પછી ફરી call કરીશ. આભાર!",
    },
    "bn-IN": {
        "opening": "নমস্কার! আমি Marico থেকে {agent} বলছি, একজন AI assistant। এই call quality-র জন্য record হচ্ছে; "
                   "এমন call না চাইলে যেকোনো সময় বলে দেবেন। আমি কি {shop}, {city}-র সঙ্গে কথা বলছি?",
        "identity_retry": "মাফ করবেন, এটা কি {shop}?",
        "readback_intro": "Order একবার confirm করে নিই:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "মোট {total} টাকা। Confirm করব?",
        "confirmed": "Order confirm হয়ে গেছে। ধন্যবাদ!",
        "repeat": "মাফ করবেন, ঠিক শুনতে পাইনি। আরেকবার বলবেন?",
        "closing": "ধন্যবাদ, আপনার দিন ভালো কাটুক!",
        "ask_order": "আজ কী পাঠাব?",
        "line_added": "{name}, {qty} {unit}, ঠিক আছে।",
        "dnc_confirm": "আর call করব না, ঠিক বুঝেছি তো?",
        "dnc_ack": "বুঝেছি। আর আপনাকে call করব না। ধন্যবাদ।",
        "silence_1": "হ্যালো? আমার কথা শুনতে পাচ্ছেন?",
        "silence_2": "হ্যালো, আপনি কি line-এ আছেন?",
        "silence_end": "মনে হচ্ছে এখন কথা বলা যাচ্ছে না। একটু পরে আবার call করব। ধন্যবাদ!",
    },
    "od-IN": {
        "opening": "ନମସ୍କାର! ମୁଁ Marico ତରଫରୁ {agent} କହୁଛି, ଜଣେ AI assistant। ଏହି call quality ପାଇଁ record ହେଉଛି; "
                   "ଏପରି call ନ ଚାହିଁଲେ ଯେକୌଣସି ସମୟରେ କହିଦିଅନ୍ତୁ। ମୁଁ କ'ଣ {shop}, {city} ସହ କଥା ହେଉଛି?",
        "identity_retry": "କ୍ଷମା କରିବେ, ଏହା କ'ଣ {shop}?",
        "readback_intro": "Order ଥରେ confirm କରିନେଉଛି:",
        "readback_line": "{name}, {qty} {unit}",
        "readback_total": "ମୋଟ {total} ଟଙ୍କା। Confirm କରିବି କି?",
        "confirmed": "Order confirm ହୋଇଗଲା। ଧନ୍ୟବାଦ!",
        "repeat": "କ୍ଷମା କରିବେ, ଠିକ୍ ଶୁଣିପାରିଲି ନାହିଁ। ଆଉ ଥରେ କହିବେ କି?",
        "closing": "ଧନ୍ୟବାଦ, ଆପଣଙ୍କ ଦିନ ଶୁଭ ହେଉ!",
        "ask_order": "ଆଜି କ'ଣ ପଠାଇବି?",
        "line_added": "{name}, {qty} {unit}, ଠିକ୍ ଅଛି।",
        "dnc_confirm": "ଆଉ call କରିବୁ ନାହିଁ, ଠିକ୍ ବୁଝିଲି ତ?",
        "dnc_ack": "ବୁଝିଗଲି। ଆଉ ଆପଣଙ୍କୁ call କରିବୁ ନାହିଁ। ଧନ୍ୟବାଦ।",
        "silence_1": "ହେଲୋ? ମୋ କଥା ଶୁଣିପାରୁଛନ୍ତି କି?",
        "silence_2": "ହେଲୋ, ଆପଣ line ରେ ଅଛନ୍ତି କି?",
        "silence_end": "ଏବେ କଥା ହୋଇପାରୁନି ବୋଧେ। ଟିକେ ପରେ ପୁଣି call କରିବି। ଧନ୍ୟବାଦ!",
    },
    "as-IN": {
        # Assamese verbs carry no gender, but the person classifier does: এজনী (a woman), এজন (a man).
        "opening": "নমস্কাৰ! মই Marico ৰ পৰা {agent} কৈছোঁ, ⟪এজনী|এজন⟫ AI assistant। এই call quality ৰ বাবে record কৰা "
                   "হৈছে; এনেকুৱা call নালাগিলে যিকোনো সময়ত কৈ দিব। মই {shop}, {city} ৰ সৈতে কথা পাতিছোঁ নেকি?",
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
        "dnc_confirm": "আৰু call নকৰিম নেকি, ঠিককৈ বুজিছোঁ নে?",
        "dnc_ack": "বুজি পালোঁ। আৰু আপোনাক call নকৰোঁ। ধন্যবাদ।",
        "silence_1": "হেল্লো? মোৰ মাত শুনিছে নে?",
        "silence_2": "হেল্লো, আপুনি line ত আছে নে?",
        "silence_end": "এতিয়া কথা পতা হোৱা নাই যেন লাগিছে। অলপ পিছত আকৌ call কৰিম। ধন্যবাদ!",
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
    if language in UNITS:
        return UNITS[language].get(selling_unit, selling_unit)
    return UNIT_WORDS.get(language, {}).get(selling_unit) or UNITS["en-IN"].get(selling_unit, selling_unit)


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
    return render_gender(_template(language, key), gender).format(agent=agent, **values)


#: Languages whose lines are written by hand in ``T``; every other language reads ``phrasebook.PHRASES`` first.
HAND_WRITTEN = frozenset({"hi-IN", "en-IN", "ta-IN"})


def _template(language: str, key: str) -> str:
    """The raw template for a key: hand-written ``T``, then the phrasebook, then English.

    Decision: for the eight phrasebook languages the phrasebook wins over ``T`` (it also carries reviewed
    corrections of their opening lines); Hindi, English and Tamil never read it, so the two sources never compete.

    Args:
        language: Language code.
        key: Template key.

    Returns:
        The template text, before gender markers and values are filled in.
    """
    if language not in HAND_WRITTEN:
        phrase = PHRASES.get(language, {}).get(key)
        if phrase:
            return phrase
    return T.get(language, {}).get(key) or T["en-IN"][key]


def has_template(language: str, key: str) -> bool:
    """True when the language has its own (non-fallback) template for ``key``.

    Args:
        language: Language code.
        key: Template key.

    Returns:
        Whether a native template exists.
    """
    return key in T.get(language, {}) or (language not in HAND_WRITTEN and key in PHRASES.get(language, {}))
