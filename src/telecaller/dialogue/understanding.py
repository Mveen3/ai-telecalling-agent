r"""Deterministic intent detection and the understanding gate (ARCHITECTURE.md section 2.4).

Code recognises the safety- and money-critical intents before any LLM call: do-not-call, a request for a person,
"are you a robot?", abuse, complaints, busy/callback, refusal, discount requests, price objections, competitor
remarks, stated shelf stock and past purchases (information, never an order), line removal, order-summary, delivery
and other-shop requests, cancelling the whole order, "hold on", "say that again", "who is this?", a wrong number,
stock-availability questions, and yes/no at the read-back. The LLM handles the open-ended remainder.
Decision (D23): rules first, over LLM intent detection, so compliance (CS16, CS10, E04) never depends on a model
noticing a phrase; these turns also cost no LLM latency, and every rule is unit-tested.

Matching rules:
- Every pattern runs on ``fold(text)``: ``normalise`` plus nukta and chandrabindu folding, so फ़ोन / फोन and
  हाँ / हां are the same word.
- Short words are matched as WHOLE words with ``_w(...)``, whose boundaries treat Indic vowel signs and viramas as part
  of a word. Python's ``\b`` does not (combining marks are not ``\w``), which let "हो" match inside "होल्ड" and "जी"
  inside "जीरा".
- A confirmation (``is_confirmation``) is stricter than an affirmative: a yes-word with no question, hedge, deferral,
  contrast or hold word. It gates every step that commits something: the read-back, accepting an offer, identity.

Word lists cover romanised Hindi, Devanagari, English and the main forms of the other dataset languages; native
speakers extend them (a user action).
REQ: C-1, C-3, CS02, CS06, CS08, CS09, CS10, CS15, CS16, CS17, CS19, E04, E12, E22, E23, E24, E29, E30, E39, E41,
E46-E48, E51, E53, E58, E59.
"""

from __future__ import annotations

import re
from functools import lru_cache

from telecaller.domain.quantity import normalise, parse_quantity

#: Characters that count as part of a word for whole-word matching: ASCII word characters and every Indic block from
#: Devanagari to Malayalam (U+0900-U+0DFF), including combining vowel signs and viramas.
_WORDCH = r"\wऀ-෿"
_L = rf"(?<![{_WORDCH}])"
_R = rf"(?![{_WORDCH}])"


def _fold_chars(text: str) -> str:
    """Drop nukta signs and turn chandrabindu into anusvara (spelling variants STT output mixes freely).

    Args:
        text: Text or a regex pattern (only the two marks change, never regex syntax).

    Returns:
        The folded text.
    """
    for nukta in ("़", "়", "਼", "઼", "଼"):
        text = text.replace(nukta, "")
    return text.replace("ँ", "ं").replace("ঁ", "ং")


@lru_cache(maxsize=4096)
def fold(text: str) -> str:
    """Normalise a transcript for intent matching.

    Args:
        text: Raw transcript.

    Returns:
        ``normalise(text)`` with nukta and chandrabindu folded (cached: the engine asks many questions per turn).
    """
    return _fold_chars(normalise(text))


def _w(*alternatives: str) -> str:
    """A whole-word alternation that works in every script (see the module docstring).

    Args:
        *alternatives: Regex alternatives (words or short phrases).

    Returns:
        ``(?<!word)(?:a|b|...)(?!word)`` as a pattern string.
    """
    return f"{_L}(?:{'|'.join(alternatives)}){_R}"


def _P(*patterns: str) -> list[re.Pattern[str]]:
    """Compile folded patterns.

    Args:
        *patterns: Regex pattern strings.

    Returns:
        Compiled patterns (the pattern text is folded like the input, so lists may use either spelling).
    """
    return [re.compile(_fold_chars(p)) for p in patterns]


def _has(text: str, patterns: list[re.Pattern[str]]) -> bool:
    """True when any pattern matches the folded text.

    Args:
        text: Utterance (raw).
        patterns: Compiled patterns from ``_P``.

    Returns:
        Whether any pattern matches.
    """
    t = f" {fold(text)} "
    return any(p.search(t) for p in patterns)


def _strip(text: str, patterns: list[re.Pattern[str]]) -> str:
    """Remove every match of the patterns from the folded text (used to drop neutral phrases before a check).

    Args:
        text: Utterance (raw).
        patterns: Compiled patterns.

    Returns:
        The folded text with the matches replaced by spaces.
    """
    t = f" {fold(text)} "
    for p in patterns:
        t = p.sub(" ", t)
    return t


# ---------------------------------------------------------------------------------------------- yes / no
#: Yes-words in every call language. Decision: the Marathi "ho"/"हो" and the Assamese "হয়" count only in calls in
#: those languages, because in Hindi and Bengali they are the verb "is/be" and made "हो सकता है" (maybe) a yes.
YES_COMMON = _P(_w(
    "haan", "haa", "han", "ha", "haanji", "hanji", "ji", "jee", "yes", "yeah", "yep", "yup", "ok", "okay", "okey",
    "theek", "thik", "thick", "bilkul", "sahi", "confirm", "confirmed", "done", "pakka", "chalega", "sure", "fine",
    "correct", "right", "absolutely", "of course", "sari", "seri", "aamaa", "aama", "aamam", "amam", "avunu", "aunu",
    "houdu", "haudu", "athe", "sare", "hoi", "hya", "barabar", "hau",
    "हां", "हांजी", "जी", "ठीक", "बिल्कुल", "बिलकुल", "सही", "पक्का", "चलेगा", "कन्फर्म", "ओके", "यस", "होय", "बरोबर",
    "ஆமா", "ஆமாம்", "ஆம்", "சரி", "ஓகே", "கண்டிப்பா", "అవును", "సరే", "ఓకే", "అలాగే", "ಹೌದು", "ಸರಿ",
    "ಓಕೆ", "ಆಯ್ತು", "അതെ", "ശരി", "ഓക്കേ", "ഉവ്വ്", "હા", "હાં", "બરાબર", "ઓકે", "ચાલશે", "হ্যাঁ", "হাঁ", "ঠিক",
    "ওকে", "ହଁ", "ଠିକ", "ହଉ", "বাৰু"))
YES_BY_LANGUAGE = {"mr-IN": _P(_w("ho", "हो")), "as-IN": _P(_w("হয়", "হয়", "হয়"))}
#: Request verbs that accept on their own at a read-back or an offer ("bhej do", "kar dijiye", "அனுப்புங்க").
GO_VERBS = _P(_w(
    "bhej do", "bhej dijiye", "bhej dijie", "bhej dena", "bhejo", "bhejiye", "bhej", "de do", "de dijiye", "de dena",
    "kar do", "kar dijiye", "kar dijie", "kar dena", "karo", "kijiye", "chalo", "go ahead", "proceed", "place it",
    "place kar", "send it", "send", "do it", "please do", "likh lo", "likh lijiye", "likh lijie", "likh do",
    "likh dijiye", "likh dena", "note kar lo", "note kar lijiye", "note karo", "note kar do", "write it down",
    "लिख लो", "लिख लीजिए", "लिख लीजिये", "लिख दो", "लिख दीजिए", "नोट कर लो", "नोट कर लीजिए",
    "भेज दो", "भेज दीजिए", "भेज दीजिये", "भेज देना", "भेजो",
    "भेजिए", "दे दो", "दे दीजिए", "दे दीजिये", "कर दो", "कर दीजिए", "कर दीजिये", "कर देना", "करो", "कीजिए", "चलो",
    "அனுப்புங்க", "அனுப்பு", "பண்ணுங்க", "போடுங்க", "குடுங்க", "கொடுங்க", "పంపండి", "చేయండి", "ಕಳಿಸಿ", "ಮಾಡಿ",
    "അയക്കൂ", "ചെയ്യൂ", "पाठवा", "करा", "द्या", "મોકલો", "કરો", "આપો", "পাঠান", "পাঠাও", "করুন", "দিন", "ପଠାନ୍ତୁ",
    "କରନ୍ତୁ", "ଦିଅନ୍ତୁ", "পঠিয়াওক", "কৰক", "দিয়ক"))
#: "Go ahead" replies to "can we talk for two minutes?" or the identity question ("boliye", "சொல்லுங்க").
GO_AHEAD = _P(_w(
    "boliye", "boliyе", "bolo", "bolie", "bataiye", "bataie", "batao", "batayiye", "bataye", "kahiye", "kaho",
    "suniye", "sunao", "sunaiye", "speaking", "go ahead", "tell me", "sollunga", "sollungo", "sollu", "pesalam",
    "pesunga", "cheppandi", "cheppu", "matladochu", "matladandi", "heli", "helu", "parayoo", "parayu", "sanga",
    "bolun", "kuhantu", "kowok", "बोलिए", "बोलिये", "बोलो", "बताइए", "बताइये", "बताओ", "बताएं", "कहिए", "सुनिए",
    "सुनाइए", "சொல்லுங்க", "சொல்லுங்கள்", "சொல்லு", "பேசலாம்", "பேசுங்க", "చెప్పండి", "చెప్పు", "మాట్లాడొచ్చు",
    "మాట్లాడండి", "ಹೇಳಿ", "ಹೇಳು", "ಮಾತಾಡಿ", "പറയൂ", "പറഞ്ഞോളൂ", "പറയു", "बोला", "सांगा", "બોલો", "કહો", "বলুন",
    "বলো", "বলেন", "କୁହନ୍ତୁ", "କୁହ", "কওক", "কওঁক", "কোৱা"))
#: Negations. Decision: "na"/"ना" is a "no" only at the start of a turn or alone ("na, rehne do"); after a verb it is
#: a softening tag ("haan bhej do na") and must not turn a yes into a no.
DENY_WORDS = _P(_w(
    "nahi", "nahin", "nai", "nahee", "no", "nope", "nah", "mat", "illa", "illai", "ille", "vendam", "venda",
    "vendaam", "vaddu", "beda", "nako", "nakko", "nathi", "नहीं", "नही", "मत", "नको", "नाही", "இல்லை", "இல்ல",
    "வேண்டாம்", "வேணாம்", "வேணா", "వద్దు", "కాదు", "లేదు", "ಬೇಡ", "ಇಲ್ಲ", "ಬೇಡಾ", "വേണ്ട", "ഇല്ല", "ના", "નથી",
    "નહીં", "না", "নাই", "নেই", "ନା", "ନାହିଁ", "নহয়", "নালাগে"))
DENY_LEADING = _P(rf"^\s*{_w('na', 'ना', 'naa')}")
#: Phrases that contain a negation but are not a "no" ("koi baat nahi" = no problem, "kyun nahi" = why not).
NEUTRAL = _P(_w("koi baat nahi", "koi baat nahin", "no problem", "no issue", "no worries", "no tension",
                "chinta mat karo", "chinta mat kijiye", "tension mat lo", "tension nahi", "कोई बात नहीं", "चिंता मत",
                "பரவாயில்லை"))
#: "Why not": a yes that contains a question word and a negation; removed before both checks once counted as a yes.
WHY_NOT = _P(_w("kyun nahi", "kyon nahi", "kyu nahi", "why not", "क्यों नहीं", "क्यूं नहीं"))
#: "Nothing else" phrases: a finished list, not a refusal and not a "no" to the read-back.
DONE_ELSE = _P(_w(
    "aur kuch nahi", "aur kuch nahin", "aur kuchh nahi", "kuch aur nahi", "aur nahi", "aur kuch nahi chahiye",
    "aur kuch nahin chahiye", "aur kuch bhi nahi", "nothing else", "nothing more", "no more", "anything else nahi",
    "और कुछ नहीं", "कुछ और नहीं", "और नहीं", "और कुछ भी नहीं", "வேற ஒன்னும் இல்ல", "வேற எதுவும் வேண்டாம்",
    "வேற ஒன்னும் வேண்டாம்", "ఇంకేమీ లేదు", "ఇంకేమీ వద్దు", "ಬೇರೆ ಏನೂ ಬೇಡ", "വേറെ ഒന്നും വേണ്ട", "आणखी काही नाही",
    "बाकी काही नको", "બીજું કંઈ નહીં", "আর কিছু না", "আর কিছু লাগবে না", "ଆଉ କିଛି ନାହିଁ", "আৰু একো নালাগে"))
DONE = DONE_ELSE + _P(_w(
    "bas", "bass", "bas itna", "bas itna hi", "bas yahi", "that's all", "thats all", "that is all", "that's it",
    "thats it", "itna hi", "itna kaafi", "itna hi kaafi", "itna hi theek", "ho gaya", "ho gya", "enough", "done",
    "बस", "इतना ही", "इतना काफी", "हो गया", "काफी है", "போதும்", "அவ்வளவு தான்", "அவ்வளவுதான்", "அவ்ளோ தான்",
    "அவ்ளோதான்", "అంతే", "చాలు", "ಸಾಕು", "ಅಷ್ಟೇ", "മതി", "അത്ര മതി", "एवढेच", "इतकेच", "पुरे", "બસ", "એટલું જ",
    "ব্যাস", "বাস", "এটুকুই", "ବାସ୍", "ଏତିକି", "এইখিনিয়েই"))
#: "Kuch aur", "ek aur cheez", "aur add karna hai", "one more thing": the retailer wants to add a line. At the read-back
#: this reopens the list instead of confirming ("add karo" contains a request verb); "aur kuch nahi" is the opposite.
ADD_MORE = _P(_w("kuch aur", "kuchh aur", "aur bhi", "ek aur", "aur add", "add karna", "add karo", "add kar do",
                 "add kijiye", "add kar lo", "aur likho", "aur likhna", "aur likh lo", "aur chahiye", "aur dena hai",
                 "aur bhejna hai", "one more", "add more", "something else", "something more", "a few more",
                 "add something", "कुछ और", "और भी", "एक और", "और add", "add करना", "add करो", "और लिखो",
                 "और चाहिए", "வேற ஒன்னு", "இன்னொன்னு", "இன்னும் ஒன்று"))
#: "Baaki kal", "baaki baad mein", "rest tomorrow": the retailer is finished for today; the rest is a later order.
REST_LATER = _P(_w("baaki kal", "baki kal", "baaki baad mein", "baki baad me", "baaki baad me", "baaki phir",
                   "baki phir", "baaki agli baar", "baki agli bar", "rest tomorrow", "rest later", "rest next time",
                   "बाकी कल", "बाकी बाद में", "बाकी फिर", "बाकी अगली बार"))
#: Words that make a yes something else: a question, a deferral, a contrast, a hold or a hedge (P0 at the read-back).
QUESTION_WORDS = _P(_w(
    "kya", "kyaa", "kyun", "kyon", "kyu", "kab", "kaun", "kaunsa", "kaunsi", "kaunse", "kaise", "kaisa", "kaisi",
    "kahan", "kidhar", "kitna", "kitni", "kitne", "what", "whats", "what's", "how", "when", "which", "who", "why",
    "where", "enna", "eppo", "evvalavu", "ethana", "yaaru", "enti", "emiti", "entha", "eshtu", "ethra",
    "क्या", "क्यों", "क्यूं", "कब", "कौन", "कौनसा", "कैसे", "कैसा", "कैसी", "कहां", "किधर", "कितना", "कितनी", "कितने",
    "काय", "कधी", "किती", "कुठे", "என்ன", "ஏன்", "எப்போ", "எப்போது", "எவ்வளவு", "எத்தனை", "யார்", "எங்கே",
    "எப்படி", "எது", "ఏమిటి", "ఏంటి", "ఎందుకు", "ఎప్పుడు", "ఎంత", "ఎన్ని", "ఎవరు", "ఎక్కడ", "ఎలా", "ಏನು", "ಯಾಕೆ",
    "ಯಾವಾಗ", "ಎಷ್ಟು", "ಯಾರು", "ಎಲ್ಲಿ", "ಹೇಗೆ", "എന്ത്", "എന്തിന്", "എപ്പോൾ", "എത്ര", "ആര്", "എവിടെ", "എങ്ങനെ",
    "શું", "કેમ", "ક્યારે", "કેટલું", "કેટલા", "કોણ", "ક્યાં", "কী", "কি", "কেন", "কখন", "কত", "কে", "কোথায়",
    "কেমন", "কিয়", "কেতিয়া", "কিমান", "କଣ", "କାହିଁକି", "କେବେ", "କେତେ", "କିଏ", "କିପରି"))
TIME_WORDS = _P(_w(
    "kal", "parso", "parson", "baad", "baadmein", "later", "tomorrow", "sochke", "soch", "sochkar", "sochta",
    "sochti", "sochenge", "think", "कल", "परसों", "बाद", "सोच", "सोचकर", "सोचके", "நாளை", "நாளைக்கு", "அப்புறம்",
    "பிறகு", "யோசிச்சு", "రేపు", "తర్వాత", "ನಾಳೆ", "ನಂತರ", "നാളെ", "പിന്നെ", "उद्या", "नंतर", "કાલે", "પછી", "কাল",
    "পরে", "କାଲି", "ପରେ", "কালি", "পিছত"))
CONTRAST = _P(_w("par", "lekin", "magar", "but", "however", "kintu", "parantu", "पर", "लेकिन", "मगर", "किंतु",
                 "परंतु", "ஆனா", "ஆனால்", "కానీ", "ಆದರೆ", "പക്ഷേ", "पण", "પણ", "কিন্তু", "କିନ୍ତୁ"))
HOLD = _P(_w("hold", "hold on", "hold karo", "hold kijiye", "ruko", "rukiye", "rukna", "ruk jao", "rukie", "wait",
             "one sec", "one second", "one minute", "just a sec", "just a second", "just a minute", "ek pal",
             "होल्ड", "रुको", "रुकिए", "रुकिये", "रुकना", "ஒரு நிமிஷம்", "இருங்க", "ఒక్క నిమిషం", "ఆగండి",
             "ಒಂದು ನಿಮಿಷ", "ಇರಿ", "ഒരു മിനിറ്റ്", "നിൽക്കൂ", "थांबा", "एक मिनिट", "એક મિનિટ", "এক মিনিট", "দাঁড়ান",
             "ଟିକେ ରୁହନ୍ତୁ", "এক মিনিট ৰখক"),
          rf"{_L}(?:ek|1|one|do|2|ek do)\s+(?:minute|minat|min|second|sec|seconds|minutes){_R}",
          rf"{_L}(?:एक|1|दो|2)\s+(?:मिनट|सेकंड|सेकेंड|पल){_R}")
HEDGE = _P(_w("shayad", "sayad", "shaayad", "ho sakta", "ho sakti", "ho sake", "pata nahi", "pata nahin", "maybe",
              "perhaps", "probably", "not sure", "dekhte hain", "dekhenge", "dekhta hoon", "dekhti hoon", "dekh ke",
              "शायद", "हो सकता", "हो सकती", "पता नहीं", "देखते हैं", "देखेंगे", "देखता हूं", "ஒருவேளை", "தெரியல",
              "బహుశా", "ಬಹುಶಃ", "ഒരുപക്ഷേ", "कदाचित", "કદાચ", "হয়তো", "ହୁଏତ"))


def _yes(text: str, lang: str | None) -> bool:
    """True when the turn contains a yes-word of the call language.

    Args:
        text: Utterance (raw).
        lang: The call language (None = only the yes-words shared by every language).

    Returns:
        Whether a yes-word is present.
    """
    return _has(text, YES_COMMON) or (lang in YES_BY_LANGUAGE and _has(text, YES_BY_LANGUAGE[lang]))


def is_negative(text: str) -> bool:
    """A no ("nahi", "no", "illa", "vaddu" ...); "koi baat nahi" (no problem) and a trailing "na" tag are not.

    Args:
        text: Utterance.

    Returns:
        Whether the turn is a negative.
    """
    t = _strip(text, NEUTRAL + WHY_NOT)
    return any(p.search(t) for p in DENY_WORDS) or any(p.search(t) for p in DENY_LEADING)


def is_affirmative(text: str, lang: str | None = None) -> bool:
    """A yes ("haan", "ji", "theek hai", "ok", "sari", "avunu" ...) with no negation.

    Lenient on purpose: it answers low-stakes questions (go ahead, which pack). Steps that commit something use
    ``is_confirmation``.

    Args:
        text: Utterance.
        lang: The call language (enables the Marathi "ho" and Assamese "হয়" yes-words in those calls).

    Returns:
        Whether the turn is an affirmative.
    """
    return _yes(text, lang) and not is_negative(text)


def is_confirmation(text: str, lang: str | None = None) -> bool:
    """A real yes that may commit something: a yes-word or a go-verb, and nothing that makes it conditional.

    Rejected: a question mark or a question word ("haan par rate kya lagaya?", "सही है?"), a deferral or time word
    ("ठीक है, कल बताता हूँ"), a contrast ("haan lekin ..."), a hold ("जी, एक सेकंड", "होल्ड करो"), a hedge ("हो सकता है"),
    and any negation. "Nothing else" phrases ("haan, aur kuch nahi") and "no problem" are dropped before the check.

    Decision: a strict gate, over the lenient affirmative, at the read-back, offers and identity, because a wrong "no"
    costs one re-ask while a wrong "yes" places an unwanted order or discloses purchase history (CS15, CS17).

    Args:
        text: Utterance (raw: the question mark is read before normalisation removes it).
        lang: The call language.

    Returns:
        Whether the turn is an unconditional yes. REQ: CS17, CS15, I6.
    """
    if "?" in text or "？" in text:
        return False
    t = _strip(text, NEUTRAL + DONE_ELSE)
    yes = any(p.search(t) for p in YES_COMMON + GO_VERBS + WHY_NOT) \
        or (lang in YES_BY_LANGUAGE and any(p.search(t) for p in YES_BY_LANGUAGE[lang]))
    if not yes:
        return False
    t = _strip(t, WHY_NOT)
    blockers = DENY_WORDS + DENY_LEADING + QUESTION_WORDS + TIME_WORDS + CONTRAST + HOLD + HEDGE + CANCEL_ORDER \
        + REMOVE + DECLINE_OFFER
    return not any(p.search(t) for p in blockers)


def is_go_ahead(text: str, lang: str | None = None) -> bool:
    """A go-ahead to "can we talk?" ("haan boliye", "बोलिए", "சொல்லுங்க", "ok"), with no negation or busy words.

    Args:
        text: Utterance.
        lang: The call language.

    Returns:
        Whether the retailer agreed to continue. REQ: FR-02.
    """
    return (_yes(text, lang) or _has(text, GO_AHEAD)) and not is_negative(text) and not is_busy(text)


def has_yes_word(text: str, lang: str | None = None) -> bool:
    """True when the turn contains a yes-word of the call language, whatever else it says.

    Used where a yes followed by another intent still answers the question asked, e.g. the identity question:
    "haan ji, par abhi busy hoon" confirms the shop and declines only the time.

    Args:
        text: Utterance.
        lang: The call language.

    Returns:
        Whether a yes-word is present.
    """
    return _yes(text, lang)


def has_go_verb(text: str) -> bool:
    """True when the turn contains a request verb ("bhej do", "kar dijiye", "send", "அனுப்புங்க").

    Args:
        text: Utterance.

    Returns:
        Whether a go-verb is present.
    """
    return _has(text, GO_VERBS)


def is_question(text: str) -> bool:
    """True for a question: a question mark in the raw text or a question word ("kitni", "kya", "என்ன", "what").

    Args:
        text: Utterance (raw).

    Returns:
        Whether the turn asks something.
    """
    return "?" in text or _has(text, QUESTION_WORDS)


def is_hedge(text: str) -> bool:
    """"Maybe", "ho sakta hai", "शायद", "पता नहीं": not a yes (CS15 at the identity question).

    Args:
        text: Utterance.

    Returns:
        Whether the turn hedges.
    """
    return _has(text, HEDGE)


def wants_hold(text: str) -> bool:
    """"Ek minute", "hold karo", "रुको", "one sec": the retailer asks the agent to wait, not to act.

    Args:
        text: Utterance.

    Returns:
        Whether the turn asks the agent to hold.
    """
    return _has(text, HOLD)


# ---------------------------------------------------------------------------------------------- identity
WHO = _P(_w("aap kaun", "aap kon", "kaun bol", "kon bol", "kaun hai", "kaun ho", "kaun hain", "tum kaun",
            "who is this", "who's this", "whos this", "who are you", "who is calling", "who is speaking",
            "kahan se", "kaha se", "where are you calling from", "aapka naam", "your name", "naam kya",
            "kaun si company", "kaunsi company", "kis company", "which company", "kya chahiye aapko",
            "aapko kya chahiye", "kya kaam hai", "kis liye call", "kisliye call", "kis liye phone", "kyun call",
            "kyon call", "kyu call", "call kyun", "phone kyun", "why are you calling", "why did you call",
            "what do you want", "what is this about", "what's this about", "kis baare mein", "kis bare me",
            "क्या चाहिए आपको", "आपको क्या चाहिए", "क्या काम है", "किस लिए फोन", "किस लिए कॉल", "क्यों फोन", "कॉल क्यों",
            "आप कौन", "कौन बोल", "कौन है", "कौन हो", "कहां से", "आपका नाम", "நீங்க யாரு", "நீங்கள் யார்", "யார் பேசுறது",
            "யாரு", "మీరు ఎవరు", "ఎవరు మాట్లాడుతున్నారు", "ನೀವು ಯಾರು", "ಯಾರು ಮಾತಾಡ್ತಿರೋದು", "നിങ്ങൾ ആരാണ്", "ആരാണ്",
            "तुम्ही कोण", "कोण बोलतंय", "આપ કોણ", "તમે કોણ", "আপনি কে", "কে বলছেন", "ଆପଣ କିଏ", "আপুনি কোন"),
         rf"{_w('kaun', 'kon', 'कौन', 'who')}\s*$")
WRONG_NUMBER = _P(_w("wrong number", "galat number", "rong number", "रॉन्ग नंबर", "गलत नंबर", "गलत नम्बर",
                     "no one by that name", "nobody by that name", "you have the wrong", "ராங் நம்பர்",
                     "தப்பான நம்பர்", "రాంగ్ నంబర్", "ತಪ್ಪು ನಂಬರ್", "തെറ്റായ നമ്പർ", "चुकीचा नंबर", "ખોટો નંબર",
                     "ভুল নম্বর", "ଭୁଲ ନମ୍ବର"),
                  rf"{_L}(?:yahan|yaha|idhar|yeh|ye)\s+(?:koi\s+)?\S+\s+(?:nahi|nahin)\s+(?:hai|hain|rehta|milega)",
                  r"यहां कोई .*नहीं")


def asks_who(text: str) -> bool:
    """"Aap kaun?", "who is this?", "kahan se?": the retailer asks who is calling (answered, then identity re-asked).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked who the caller is.
    """
    return _has(text, WHO)


def is_wrong_number(text: str) -> bool:
    """"Wrong number", "galat number", "yahan koi Sharma nahi hai": close politely (CS15, WRONG_PARTY).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer said this is not the shop.
    """
    return _has(text, WRONG_NUMBER)


# ---------------------------------------------------------------------------------------------- compliance intents
# Opt-out phrasings per language (C-1, C-3); the opening tells the retailer they can say this at any time.
# Decision: up to two words may sit between "call/phone" and the negation ("call mat kiya karo", "phone kabhi mat
# karna"), and nukta spellings fold to one form (फ़ोन = फोन), because those variants were missed in testing.
_CALL = r"(?:call|calls|phone|fon|फोन|कॉल|काल)"
DNC = _P(
    rf"{_L}{_CALL}\s+(?:\S+\s+){{0,2}}(?:mat|na|nahi|nahin|मत|ना|नहीं)\s+(?:kiya\s+|किया\s+)?"
    rf"(?:karo|karna|kijiye|kariye|karein|karen|kiya karo|करो|करना|कीजिए|कीजिये|करिए|करें|करे|किया करो)",
    rf"{_L}(?:mat|मत)\s+{_CALL}\s+(?:karo|karna|kijiye|करो|करना|कीजिए)",
    r"\b(don'?t|do not|never|stop)\s+(call|calling|phone|phoning|ring)", r"\bdo not disturb\b",
    rf"{_L}{_CALL}\s+(?:karna\s+)?(?:band|bandh)\s+(?:karo|kar do|kijiye|kariye|kar dijiye)",
    r"(?:कॉल|call|फोन)\S*\s+(?:करना\s+)?बंद\s*कर", r"\b(aisi|aise|ye|yeh)\s+calls?\s+(mat|nahi|nahin)\b",
    rf"(?:ऐसी|ये|यह)\s*{_CALL}\S*\s*(?:मत|नहीं)", r"(dobara|phir se|fir se|aage se|kabhi)\s+.*(mat|मत)\s+(kar|कर)",
    r"(दोबारा|फिर से|आगे से|कभी)\s+.*मत\s+कर",
    rf"{_L}(?:mera|mere|hamara|humara|meri)\s+(?:number|no|mobile number|phone number)\s+(?:\S+\s+){{0,3}}"
    rf"(?:hata|hatao|hata do|hata dijiye|delete|remove|nikal|nikalo|nikal do){_R}",
    r"(मेरा|हमारा)\s+(नंबर|नम्बर)\s+.*(हटा|डिलीट|निकाल)", r"\b(remove|delete) my (number|name)\b",
    r"\btake (me|my number|my name) off\b", r"\bunsubscribe\b",
    r"\b(stop|no more)\s+(these\s+|such\s+|your\s+)?calls?\b", r"\bdon'?t want (these|any|such|your) calls\b",
    rf"{_CALL}\s+(?:\S+\s+){{0,2}}nahi\s+(?:aana|aani|aaye|aane)\s+chahiye",
    rf"{_CALL}\S*\s+(?:\S+\s+){{0,1}}नहीं\s+(?:आना|आनी|आए|आने)\s+चाहिए",
    rf"{_CALL}\s+kabhi\s+(?:bhi\s+)?(?:nahi|nahin|mat)\b", r"(कॉल|फोन|call)\S*\s+कभी\s+(भी\s+)?(नहीं|मत)",
    r"call பண்ணாதீங்க|அழைக்க வேண்டாம்|(போன்|கால்|call)\s+பண்ண\s+வேண்டாம்|(போன்|கால்|call)\s+பண்ணாதீங்க",
    r"call చేయకండి|(ఫోన్|కాల్|call)\s+చేయొద్దు", r"call ಮಾಡಬೇಡಿ|(ಫೋನ್|ಕಾಲ್|call)\s+ಮಾಡಬೇಡಿ", r"call ചെയ്യരുത്",
    r"(call|फोन|कॉल)\s*करू\s*नका", r"(call|ફોન|કૉલ)\s*(ના|ન)\s*(કરશો|કરો|કરતા)",
    r"(call|ফোন|কল)\s*(করবেন|করবে|কোরো|করো)\s*না", r"(call|ଫୋନ|କଲ)\S*\s*(କରନ୍ତୁ|କରିବେ)\s*ନାହିଁ",
    r"(call|ফোন|কল)\s*নকৰিব")
# A possible opt-out that could also mean "not now" ("call nahi chahiye"): confirmed before it is recorded.
MAYBE_DNC = _P(r"\b(calls?|phone)\s+(nahi|nahin|nai)\s+(chahiye|chahie|chaiye)\b", r"(कॉल|call)\S*\s*नहीं\s*चाहिए",
               r"\bno calls?\b", r"calls?\s*(வேண்டாம்|వద్దు|ಬೇಡ|വേണ്ട|नको|ન જોઈએ|નથી જોઈતા|চাই না|লাগবে না|"
               r"ଦରକାର ନାହିଁ|ଚାହୁଁନି|নালাগে)")
# "Are you a robot / a human?" is a question about the agent (E04), checked before a request for a person.
ROBOT = _P(_w("robot", "bot", "machine", "computer", "recording", "recorded", "रोबोट", "मशीन", "कंप्यूटर", "ரோபோ",
              "மெஷின்", "రోబో", "ರೋಬೋ", "റോബോട്ട്"),
           rf"{_L}(?:ai|a i)\s+(?:ho|hai|hain|hoon|h|se)\b",
           r"\bare you (a |an )?(real|human|robot|bot|machine|person|ai|computer|recording|live)\b",
           r"\b(insaan|insan|asli|real|zinda|sach me)\s+(ho|hai|hain|h)\b",
           r"\b(kya )?(aap|tum)\s+(insaan|insan|asli|real|robot|machine|ai)\b",
           r"(इंसान|असली)\s+(हो|है|हैं)", r"क्या\s+(आप|तुम)\s+(इंसान|असली|रोबोट|मशीन)",
           r"மனுஷனா|மனிதரா|நிஜமான ஆளா")
# A request for a person needs a person word and a request ("insaan se baat karao", "talk to someone").
_PERSON = (r"(?:insaan|insan|aadmi|admi|manager|person|human|agent|salesman|sales ?wale|sales ?wala|sales ?rep|"
           r"representative|senior|supervisor|officer|staff|kisi aur|kisi bande|kisi se|kisi|company ke|distributor|"
           r"real person|asli aadmi|team|boss|malik)")
HUMAN = _P(rf"\b{_PERSON}\b.*\b(?:baat|bat|connect|transfer|bhejo|bhej do|bulao|bula do|call karao|milao|"
           rf"phone karao|se baat)\b",
           r"\b(talk|speak) (to|with) (a |an |the |your |some(one|body)|real|human|person|manager|sales)",
           r"\bconnect (me )?(to|with)\b", r"\btransfer (the call|me|my call)\b",
           r"\b(sales|salesman|aadmi|banda) (ko|wale ko) (bhejo|bhej do|bulao)\b",
           r"(इंसान|आदमी|मैनेजर|सेल्समैन|किसी|सीनियर|मालिक)\S*\s.*(बात|भेज|बुला|मिला)",
           r"மனிதர்\S*\s.*பேச|ஆள்\S*\s.*பேச|மேனேஜர்\S*\s.*பேச", r"మనిషి\S*\s.*మాట్లాడ", r"ಮನುಷ್ಯ\S*\s.*ಮಾತಾಡ")
# Abuse needs an insult aimed at the caller or a "shut up"; "sorry, stupid question" and "chup chaap bhej do" are not.
ABUSE = _P(r"\b(bakwas|bakwaas|bakvas)\s+(band|mat|na|bandh)\b", r"\bshut up\b",
           r"\bchup\s+(raho|rah|kar|karo|ho ja|ho jao|baitho)\b",
           r"\b(tum|aap|tu|tumlog|tum log|aap log)\s+(log\s+)?(pagal|bewakoof|bevkoof|chor|ullu|gadha|kamine?|"
           r"chutiya|idiot|stupid|fraud)\b", r"\b(bewakoof|bevkoof|idiot|bastard|nonsense)\b(?!.*\b(question|sorry)\b)",
           r"\b(dimaag|dimag) (kharab|mat kha)\b", r"बकवास\s+(बंद|मत)", r"चुप\s+(रहो|कर|करो|हो जा)",
           r"(तुम|आप|तू)\s+(लोग\s+)?(पागल|बेवकूफ|चोर|गधे|कमीने)", r"बेवकूफ", r"दिमाग (खराब|मत खा)")
BUSY = _P(r"\b(busy|baad mein|baad me|later|abhi nahi|time nahi|free nahi|call back|callback|baad me call|bheed|"
          r"customer (hai|khade)|grahak (hai|khade)|kaam mein|driving|gaadi chala|meeting mein|abhi baat nahi)\b",
          r"बिज़ी|बिजी|बाद में|अभी नहीं|टाइम नहीं|भीड़|भीड|काम में", r"பிறகு|அப்புறம் பேசலாம்|பிஸி|బిజీ|ತರುವಾಯ|ಬಿಜಿ")
REFUSE = _P(r"\b(nahi chahiye|nahin chahiye|nai chahiye|kuch nahi chahiye|order nahi|order nahin|interested nahi|"
            r"not interested|don'?t want|no order|zarurat nahi|jarurat nahi|zaroorat nahi|abhi nahi chahiye|"
            r"mat bhejo|nahi lena|nahi lenge|nahi lunga|no thanks|no thank you|not today|order nahi dena)\b",
            r"(?<!aur )\bkuch nahi\b", r"\b(aaj|abhi) (rehne|rahne) (do|dijiye)\b", r"(आज|अभी) रहने (दो|दीजिए)",
            r"नहीं चाहिए|ऑर्डर नहीं|जरूरत नहीं|नहीं लेना|मत भेजो",
            r"(?<!और )कुछ नहीं", r"ஒன்னும் வேண்டாம்|எதுவும் வேண்டாம்|ஆர்டர் இல்லை|வேண்டாம்", r"వద్దు", r"ಬೇಡ",
            r"വേണ്ട", r"काही नको", r"नको", r"નથી જોઈતું|ના જોઈએ", r"লাগবে না|চাই না", r"ଦରକାର ନାହିଁ", r"নালাগে")


#: A word for the call itself ("call karna", "phone", "callback", "கால்"): with a time it asks for a callback.
CALL_WORD = _P(rf"{_L}(?:call|calls|calling|callback|phone|fon|ring|फोन|कॉल|கால்|போன்|ఫోన్|కాల్|ಫೋನ್|ಕಾಲ್)")


def mentions_call(text: str) -> bool:
    """True when the turn mentions the call or a phone call ("kal 11 baje call karna", "phone kar lena").

    Args:
        text: Utterance.

    Returns:
        Whether a call word is present.
    """
    return _has(text, CALL_WORD)


def wants_do_not_call(text: str) -> bool:
    """Opt-out in any phrasing: "call mat karo", "mera number delete karo", "don't call again" (CS16, C-3).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked not to be called.
    """
    return _has(text, DNC)


def maybe_do_not_call(text: str) -> bool:
    """A phrase that may be an opt-out or may only mean "not now" ("call nahi chahiye", "no calls").

    Decision: confirm these before recording a ``DNCUpdate``, over recording at once, because "abhi call nahi
    chahiye" is often "not now"; an unambiguous opt-out ("call mat karo") never waits for a confirmation.

    Args:
        text: Utterance.

    Returns:
        Whether the words could be an opt-out that is not an explicit one. REQ: C-1, C-3.
    """
    return _has(text, MAYBE_DNC) and not _has(text, DNC)


def wants_human(text: str) -> bool:
    """A request for a person (CS10; one request is enough): a person word with a request, or "talk to someone".

    "Kya aap insaan ho?" is the robot question, not a request (``asks_if_robot`` is checked first).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked for a human.
    """
    return _has(text, HUMAN) and not asks_if_robot(text)


def asks_if_robot(text: str) -> bool:
    """"Are you a robot?", "kya aap insaan ho?", "AI ho?" (E04: answer honestly, offer a person).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked if this is a bot or a human.
    """
    return _has(text, ROBOT)


def is_abusive(text: str) -> bool:
    """An insult aimed at the caller or "shut up" (E39); an apology-framed "stupid question" is not abuse.

    Args:
        text: Utterance.

    Returns:
        Whether the turn is abusive.
    """
    return _has(text, ABUSE) or _has(text, ABUSE_SLURS)


def is_busy(text: str) -> bool:
    """Busy or "call later" (CS02).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer is busy or asks to be called later.
    """
    return _has(text, BUSY)


def is_refusal(text: str) -> bool:
    """A refusal to order (CS09); "aur kuch nahi chahiye" (nothing ELSE) is a finished list, not a refusal (E-27).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer declined.
    """
    return _has(text, REFUSE) and not _has(text, DONE_ELSE)


# ---------------------------------------------------------------------------------------------- complaints
#: Delivery verbs in the past tense: what makes a number or "ki jagah" a complaint about a previous order.
_ARRIVED = (r"(?:aaya|aaye|aayi|aae|aai|aya|aye|ayi|aa gaya|aa gaye|aa gayi|mila|mile|mili|pahuncha|pahunche|"
            r"pahunchi|bheja|bheje|bheji|bhej diya|bhej diye|diya tha|de diya)")
_ARRIVED_HI = r"(?:आया|आए|आये|आई|आ गया|आ गए|आ गई|मिला|मिले|मिली|पहुंचा|पहुंचे|भेजा|भेजे|भेजी|भेज दिया)"
_ARRIVED_TA = r"(?:வந்தது|வந்துச்சு|வந்தது|வந்திருக்கு|கிடைச்சது|கிடைத்தது|அனுப்பினீங்க|அனுப்பினீர்கள்)"
COMPLAINT = _P(
    r"\b(complaint|complain|shikayat|shikayath|damaged|damage|defective|broken|expired|expiry|leak\w*|missing)\b",
    r"\b(toot|tut|toota|tuta|tooti|tuti|toote|tute|tooti hui|toota hua)\b", r"\bphat(a|i|e)\b", r"\bkharab\b",
    r"\b(wrong|galat) (product|maal|mal|saman|samaan|item|order|cheez|chiz|pack|size|delivery|bill)\b",
    r"\b(order|maal|mal|delivery|saman|samaan) galat\b", rf"\b(galat|wrong)\s+(?:\S+\s+)?{_ARRIVED}\b",
    # English: "the last delivery was short by two", "I got the wrong quantity", "order was wrong", "came short".
    r"\b(short|less) by\b", r"\b(got|received|sent|delivered)\s+(?:me\s+)?(the\s+)?wrong\b",
    r"\b(order|delivery|shipment|supply)\s+(was|is|came)\s+(wrong|short|incomplete|incorrect|damaged)\b",
    r"\bwrong (quantity|qty|count|number of)\b", r"\b(came|arrived|delivered) (short|less|broken|damaged)\b",
    rf"\b(kam|short|less|adha|aadha)\s+(?:\S+\s+)?{_ARRIVED}\b", rf"\bhi\s+{_ARRIVED}\b",
    rf"\b(nahi|nahin|nai)\s+{_ARRIVED}\b", rf"\b(ki|ke|kee)\s+jagah\b.*\b{_ARRIVED}\b",
    r"शिकायत|कंप्लेंट|डैमेज|लीक|एक्सपायर|टूट|फटा|फटी|फटे|खराब", r"गलत\s+(प्रोडक्ट|माल|सामान|आइटम|ऑर्डर|order|साइज)",
    rf"गलत\s+(?:\S+\s+)?{_ARRIVED_HI}", rf"कम\s+(?:\S+\s+)?{_ARRIVED_HI}", rf"ही\s+{_ARRIVED_HI}",
    rf"नहीं\s+{_ARRIVED_HI}", rf"(की|के)\s+जगह.*{_ARRIVED_HI}",
    r"குறைவா|குறைவாக|குறைச்சு|கம்மியா வந்த|தவறு|தப்பா|தப்பான|உடைஞ்ச|உடைந்த|லீக்|கம்ப்ளெயிண்ட்|புகார்|காலாவதி",
    rf"தான்\s+{_ARRIVED_TA}", r"வரல|வரவில்லை", r"తప్పు|తక్కువ వచ్చ|పాడైన", r"ತಪ್ಪು|ಕಡಿಮೆ ಬಂತು|ಹಾಳಾದ",
    r"തെറ്റ്|കുറവ് വന്ന|കേടായ")
#: A self-repair or an identity remark that uses the word "galat/wrong" but is not about a delivery.
NOT_COMPLAINT = _P(r"\b(galat|wrong)\s+(bola|bol diya|bol gaya|kaha|sun liya|suna|number|bataya)\b",
                   r"गलत\s+(बोला|बोल दिया|कहा|सुना|नंबर)", r"\bsorry\s+(galat|wrong)\b")
PAST_ORDER = _P(r"\b(pichhl|pichl|pichle|last order|last time|last delivery|previous|pehle wala order)",
                rf"\b{_ARRIVED}\b", r"\b(manga|mangaya|mangwaya|mangwaye|order kiya|order kiye) th[aei]\b",
                r"पिछल|आया|आई|आए|मिला|मिले|मंगाया था|मंगवाया था",
                r"போன முறை|போன தடவை|முன்னாடி|வந்தது|வந்துச்சு")


def refers_to_past_order(text: str) -> bool:
    """True when the words point at a previous delivery ("pichhla order", "kam aaya", "jo mila", "போன முறை").

    Args:
        text: Utterance.

    Returns:
        Whether the turn is about a past order.
    """
    return _has(text, PAST_ORDER)


def is_complaint(text: str) -> bool:
    """A complaint about a previous order (CS06, S3), also when it names a product and numbers.

    Covers the shortfall forms ("5 ki jagah 3 hi aaye", "kam aaya", "nahi mila", "5 தான் வந்தது"), damage ("leak thi",
    "tooti hui", "expired"), a wrong item ("galat product bheja", "Livon ki jagah Parachute aa gaya") and the words
    complaint/shikayat. A self-repair ("galat bola, 15 karo") is not a complaint.

    Decision: a complaint outranks the order path, over reading the turn's last number as a quantity, because
    turning "only 3 came" into an order for 3 is the worst possible answer to a complaint (E-3, E-33).

    Args:
        text: Utterance.

    Returns:
        Whether the turn is a complaint.
    """
    return _has(text, COMPLAINT) and not _has(text, NOT_COMPLAINT)


#: Damage words (a leaking, broken or expired pack) and wrong-item words, for the complaint ticket's type.
DAMAGE = _P(r"\b(damaged|damage|defective|broken|expired|expiry|leak\w*|toot\w*|tut[aie]|phat[aie]|kharab)\b",
            r"डैमेज|लीक|एक्सपायर|टूट|फटा|फटी|फटे|खराब", r"உடைஞ்ச|உடைந்த|லீக்|காலாவதி", r"పాడైన|ಹಾಳಾದ|കേടായ")
WRONG_ITEM = _P(r"\b(wrong|galat) (product|maal|mal|saman|samaan|item|cheez|chiz|pack|size|brand)\b",
                r"गलत\s+(प्रोडक्ट|माल|सामान|आइटम|साइज)", r"தப்பான|தவறான")


def complaint_type(text: str) -> str:
    """The kind of a complaint, for the ticket: ``damaged``, ``wrong_item`` or ``wrong_quantity``.

    Decision: shortfall is the default type, over a generic "other", because the brief's complaint scenario and
    most complaints in testing are about quantities ("5 ki jagah 3 aaye"); a damaged or wrong pack is named.

    Args:
        text: The complaint.

    Returns:
        The ticket type. REQ: CS06, S3.
    """
    if _has(text, DAMAGE):
        return "damaged"
    if _has(text, WRONG_ITEM):
        return "wrong_item"
    return "wrong_quantity"


# ---------------------------------------------------------------------------------------------- commercial intents
DISCOUNT = _P(r"\b(discount|chhoot|chhut|scheme|offer|free|kam karo rate|rate kam|margin badha|extra margin)\b",
              r"छूट|डिस्काउंट|स्कीम")
CREDIT = _P(r"\b(credit|udhaar|udhar|udhari|baad mein payment|payment baad|later payment)\b",
            # Payment terms are answered by a person, like credit: "payment kaise karna hai?", "paisa kab dena hai?".
            r"\bpayment (kaise|kab|kaha|kahan|mode|terms)\b", r"\b(paisa|paise|bill) kab (dena|bharna|dene)\b",
            r"उधार|क्रेडिट|पेमेंट (कैसे|कब)")
COMPETITOR = _P(r"\b(doosri company|dusri company|competitor|dabur|bajaj|emami|fortune|patanjali|hul|"
                r"other company)\b", r"दूसरी कंपनी")
PRICE = _P(r"\b(rate|price|kitne ka|kitna ka|mrp|margin|daam|cost|keemat|kimat)\b", r"रेट|कीमत|दाम|कितने का|एमआरपी",
           r"விலை|ரேட்")
#: "Kya fayda?", "isme kitna munafa?", "what's the benefit?": a margin question, only in question form, so "koi fayda
#: nahi" (no point) stays a decline and is never answered with a pitch.
BENEFIT_Q = _P(r"\b(kya|kitna|kitni|kaisa|what'?s?|how much)\b.*\b(fayda|faayda|faida|fayde|benefit|munafa|munaafa|"
               r"profit)\b", r"\b(fayda|faayda|faida|fayde|benefit|munafa|munaafa|profit)\b.*\b(kya|kitna|kitni)\b",
               r"(क्या|कितना).*(फायदा|फ़ायदा|मुनाफा)", r"(फायदा|फ़ायदा|मुनाफा).*(क्या|कितना)")
WHAT_ELSE = _P(r"\b(aur kya|what else|kuch naya|new kya|aur kuch hai|naya kya|kya naya|anything new|what'?s new|"
               r"aur kya kya|naya product|new product|koi naya|kya kya hai|kya kya milta)\b", r"और क्या|नया क्या|क्या नया",
               r"வேற என்ன|புதுசா என்ன")
SUGGEST = _P(r"\b(aap|tum|aaphi|tumhi)\s+(hi\s+)?(bata|batao|bataiye|bata do|bata dijiye|suggest|decide|dekh lo|"
             r"dekh lijiye|sochiye)\b", r"\bsuggest\w*\b", r"\brecommend\w*\b", r"\byour choice\b",
             r"\bjo (kam|khatam|khatm|khatam hone wala) (hai|ho|hua)\b",
             r"\b(kya|kitna) (bhejna|lena|mangana|mangwana|order karna) (chahiye|hai)\b",
             r"आप (ही )?(बता|बताइए|बताओ|बता दीजिए)", r"सजेस्ट|जो (कम|खत्म) है", r"நீங்களே சொல்லுங்க")
STOCK_FULL = _P(r"\b(stock (hai|bhara|full)|abhi (hai|pada|padi|pade)|bhara hai|bhari hai|enough stock|have enough|"
                r"maal pada|maal padi|bika nahi|nahi bika|nikla nahi|pada hai|padi hai|pade hain|rakha hai|"
                r"full hai|abhi bhi hai|already (hai|stock))\b",
                r"स्टॉक है|पड़ा है|पड़ी है|पड़े हैं|भरा है|भरी है|रखा है|बिका नहीं",
                r"ஸ்டாக் இருக்கு|இன்னும் இருக்கு|நிறைய இருக்கு")
STOCK_LOW = _P(r"\b(kam hai|kam ho gaya|kam ho raha|khatam|khatm|low|nahi bacha|almost over|finished|running out|"
               r"thoda kam|kam pad)\b", r"कम है|कम हो|खत्म|थोड़ा कम|नहीं बचा",
               r"குறைவா இருக்கு|கம்மியா இருக்கு|தீர்ந்து|முடிஞ்சு")
#: A question about the distributor's stock ("Parachute 500 ml hai kya?", "milega?", "stock mein hai?"), never a
#: statement about the retailer's own shelf (E-6, E-7).
AVAILABILITY = _P(r"\b(hai kya|h kya|hain kya|milega|milegi|milenge|mil jayega|mil jaega|mil sakta|available|"
                  r"availability|stock (mein|me|main) (hai|h|hain)|stock hai kya|kitna stock|kitna bacha|"
                  r"stock kitna|do you have|is there)\b", r"है क्या|मिलेगा|मिलेगी|मिल जाएगा|स्टॉक में|कितना स्टॉक",
                  r"இருக்கா|இருக்கிறதா|கிடைக்குமா|ஸ்டாக் இருக்கா")
# A count of units on the shelf ("abhi 10 pade hain", "sirf 2 bache hain"): information, not an order (E51).
SHELF_COUNT = _P(r"\b(pad[ae]y?|padi|bach[ae]y?|bachi|rakh[ae]|rakhi|left|remaining|in stock|on the shelf)\b",
                 r"पड़े|पड़ा|पड़ी|बचे|बचा|बची|रखे|रखा")
# Words that make a turn a request for this call, so a count or a past quantity in it is meant as an order.
CURRENT_ORDER = _P(r"\b(bhej ?do|bhejo|bhejna|bhej dena|bhej dijiye|chahiye|chaiye|de ?do|de dena|de dijiye|"
                   r"likh ?lo|likho|kar ?do|is baar|send|need|want|this time)\b",
                   r"भेज दो|भेजो|भेजना|चाहिए|दे दो|दे दीजिए|लिख लो|इस बार")
PAST_TIME = _P(r"\b(pichhl\w*|pichl\w*|pichle|last time|previous)\b", r"पिछल", r"போன முறை|போன தடவை")
PAST_VERB = _P(r"\b(li(ye|ya|i) th[aei]|mangwa(ye|ya|yi) th[aei]|manga(ye|ya|yi)? th[aei]|order kiy[ae] th[aei]|"
               r"took|ordered|bought)\b", r"लिए थे|लिया था|ली थी|मंगवाए थे|मंगवाया था|मंगाया था|मंगाए थे")
REMOVE = _P(r"\b(hata\w*|remove|nikal\w*|cancel|nahi chahiye|mat bhej\w*|rehne do|rahne do|zarurat nahi|"
            r"drop)\b", r"हटा|निकाल|कैंसल|नहीं चाहिए|मत भेज|रहने दो")
#: Cancelling the whole order (E24): "order cancel karo", "rehne do", "kuch mat bhejo", "cancel the order".
CANCEL_ORDER = _P(r"\b(order|ordr)\s+(cancel|cancle|radd|rad|kainsal)\w*", r"\bcancel\s+(the\s+|my\s+|this\s+)?"
                  r"(order|everything|all|it)\b", r"\b(rehne do|rahne do|rehne dijiye|rahne dijiye)\b",
                  r"\bkuch (bhi )?mat bhej\w*", r"\bsab (hata|cancel|radd|nikal)\w*", r"\b(forget it|never mind|"
                  r"nevermind|leave it)\b", r"\border (nahi|nahin) (dena|karna|chahiye)\b",
                  r"(ऑर्डर|order)\s+(कैंसल|रद्द)", r"रहने (दो|दीजिए)", r"कुछ (भी )?मत भेज", r"सब (हटा|कैंसल)",
                  r"(ஆர்டர்|order)\s+(வேண்டாம்|கேன்சல்|ரத்து)", r"கேன்சல் பண்ணுங்க")
#: Words that say the earlier choice stands, i.e. a decline of a suggestion ("pehle wala hi theek hai", "next time").
DECLINE_OFFER = _P(r"\b(pehle wala|pehla wala|jo hai wahi|wahi theek|itna hi theek|bas itna hi|next time|agli baar|"
                   r"phir kabhi|abhi nahi|rehne do|rahne do|chhodo|chhod do|not now|maybe later|skip)\b",
                   r"पहले वाला|अगली बार|फिर कभी|अभी नहीं|रहने दो|छोड़ो|छोड़ दो",
                   r"அடுத்த முறை|இப்போ வேண்டாம்|பிறகு பார்க்கலாம்")
PRICE_OBJECTION = _P(r"\b(price|rate|daam|dam|keemat|kimat|mrp)\b.*\b(zyada|jyada|jada|adhik|high|bahut)\b",
                     r"\b(mehenga|mehnga|mahanga|expensive|costly)\b", r"\bmargin\b.*\b(kam|kum|low|nahi)\b",
                     r"(रेट|कीमत|दाम).*(ज़्यादा|ज्यादा)", r"महंगा|मार्जिन.*कम")
# "Same as last time for everything" (E12): no product named, a past marker plus "all" or "repeat the order".
REPEAT_ALL = _P(r"\b(sab|sabhi|saara|sara|everything|all)\b.*\b(pichhl\w*|pichl\w*|last time|previous)\b",
                r"\b(pichhl\w*|pichl\w*|last time|previous)\b.*\b(sab|sabhi|saara|sara|everything|all)\b",
                r"\b(pichhl\w*|pichl\w*|last|previous|purana|wahi)\s+(wala\s+)?order\b.*\b(repeat|dohra\w*|phir|"
                r"fir|wapas|bhej\w*|same|again)\b", r"\b(repeat|same)\b.*\b(last|previous|pichhl\w*)\s+order\b",
                r"\bsame as last time\b", r"\bsame order\b", r"सब.*पिछल|पिछल.*सब", r"पिछला order.*(फिर|दोबारा|repeat)",
                r"वही order", r"போன முறை.*எல்லாம்|எல்லாம்.*போன முறை")
# "Phir bhi bhej do": the retailer knows the shelf is full and still wants the quantity (E58).
STILL_WANTS = _P(r"\b(phir bhi|fir bhi|tab bhi|still|anyway|even so|regardless)\b", r"फिर भी|तब भी")
ORDER_SUMMARY = _P(r"\b(order (repeat|dohra\w*|bata\w*|suna\w*|padh\w*|read)|repeat (the |my )?order|"
                   r"kya kya (likha|liya|order)|what did i order|read (it|the order) back|ab tak ka order|"
                   r"abhi tak kya|order kya hai)\b", r"ऑर्डर (दोहरा|बता|सुना)|क्या क्या लिखा|अब तक का")
#: "Say that again" (E-30): the pending question or the read-back is repeated, nothing changes.
REPEAT_REQUEST = _P(r"\b(repeat|dobara|dubara|fir se|phir se|ek baar aur|ek baar phir|again|say again|come again|"
                    r"pardon|kya bola|kya kaha|samajh nahi aaya|samjha nahi|suna nahi|sunai nahi)\b",
                    r"दोबारा|फिर से|एक बार और|क्या बोला|क्या कहा|समझ नहीं|सुनाई नहीं",
                    r"மறுபடி|திரும்ப சொல்லுங்க|புரியல", rf"^\s*{_w('kya', 'what', 'huh', 'sorry', 'क्या', 'हैं', 'என்ன')}\s*$")
#: "Total kitna hua?" (E-30): the order total, not a unit price.
TOTAL = _P(r"\btotal\b", r"\bkitne ka (hua|hai|bana|banta|hoga)\b", r"\bkitna (hua|bana|banta|hoga)\b",
           r"\bsab mila ?ke\b", r"\bhow much (is it|in total|altogether|total)\b", r"टोटल|कितने का (हुआ|बना|होगा)|"
           r"कितना हुआ|सब मिला", r"மொத்தம்|எவ்வளவு ஆச்சு|టోటల్|మొత్తం|ಒಟ್ಟು|മൊത്തം|एकूण|કુલ|মোট|ମୋଟ")
OTHER_SHOP = _P(r"\b(doosr[iea]|dusr[iea]|another|other|second) (dukaan|dukan|shop|branch|outlet|store)\b",
                r"दूसरी दुकान")
DELIVERY = _P(r"\b(delivery|deliver|kab (tak )?(aayega|aaega|aayegi|milega|milegi|pahunchega|aa jayega)|maal kab)\b",
              r"\b(kal|aaj|parso|kitne din|kitni der) (tak|mein|me) (aa jayega|aa jaega|aayega|aaega|mil jayega|"
              r"pahunch jayega)\b", r"डिलीवरी|कब (तक )?(आएगा|मिलेगा)|(कल|आज) तक (आ जाएगा|मिल जाएगा)")
#: A deferral of a decision ("sochke batata hoon", "kal bataunga", "I'll let you know"): a callback, not a yes.
DEFER = _P(r"\b(soch|sochke|soch ke|sochkar|soch kar|sochta|sochti|sochenge|sochna)\b",
           r"\b(kal|parso|baad mein|baad me|later|tomorrow)\s+(\S+\s+)?(bata\w*|bol\w*|confirm\w*|decide\w*|tell)\b",
           r"\b(bata\w*|confirm\w*)\s+(dunga|doonga|dungi|denge|karunga|karenge|karungi)\b",
           r"\blet me think\b", r"\b(i'?ll|i will) (tell|let you know|confirm|decide)\b",
           r"सोच|कल बता|बाद में बता|बताता हूं|बताती हूं|बताऊंगा|बताएंगे", r"யோசிச்சு|அப்புறம் சொல்றேன்|நாளைக்கு சொல்றேன்")


def wants_discount(text: str) -> bool:
    """A discount or scheme request (CS08, E21).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked for a price concession.
    """
    return _has(text, DISCOUNT)


def wants_credit(text: str) -> bool:
    """A credit or late-payment request ("udhaar chalega?"); answered as credit, never as a discount (I7).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked for credit.
    """
    return _has(text, CREDIT)


def mentions_competitor(text: str) -> bool:
    """A competitor product or scheme (CS19, E17, E48).

    Args:
        text: Utterance.

    Returns:
        Whether a competitor was mentioned.
    """
    return _has(text, COMPETITOR)


#: "Kitne size mein aata hai?", "kaun kaun se pack hain?", "which sizes?": a question about the packs on offer (E49).
SIZES = _P(r"\b(kitne|kaun|kaunse|kaun se|which|what) (kaun se )?(size|sizes|pack|packs|packing|ml)\b",
           r"\b(size|sizes|packs?) (kya|kaun|kitne|available)\b", r"कितने size|कौन से pack|कौन सा size|साइज़",
           r"என்ன size|எந்த size")


def asks_sizes(text: str) -> bool:
    """A question about which pack sizes a product comes in (E49).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked which packs exist.
    """
    return _has(text, SIZES)


def asks_price(text: str) -> bool:
    """A price, MRP or margin question (E20, E46).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked about price, or what is in it for them ("kya fayda?": the margin is the answer).
    """
    return _has(text, PRICE) or _has(text, BENEFIT_Q) or (("?" in text or "？" in text)
                                                          and _has(text, _P(r"\b(fayda|faayda|faida|benefit)\b")))


def is_done(text: str) -> bool:
    """"Bas", "that's all", "aur kuch nahi chahiye", "हो गया", "போதும்": the retailer has finished its own list.

    Args:
        text: Utterance.

    Returns:
        Whether the retailer is done listing items.
    """
    if not _has(text, DONE):
        return False
    # "Ho gaya" closes a list only in a short turn: "wife se ladai ho gaya" is a sentence, not "that's all".
    if len(text.split()) > 4 and not _has(_strip(text, HO_GAYA), DONE):
        return False
    return True


#: "Ho gaya" / "हो गया": "done" only in a short turn (see ``is_done``).
HO_GAYA = _P(_w("ho gaya", "ho gya", "हो गया"))


def says_nothing_else(text: str) -> bool:
    """"Aur kuch nahi", "nothing else", "और कुछ नहीं": the list is finished (not a "no" to what was just asked).

    Args:
        text: Utterance.

    Returns:
        Whether the turn contains a "nothing else" phrase.
    """
    return _has(text, DONE_ELSE)


def wants_more_items(text: str) -> bool:
    """"Kuch aur", "ek aur cheez", "aur add karna hai": the retailer wants to add a line before finishing.

    Args:
        text: Utterance.

    Returns:
        Whether the turn asks to add more, with no "nothing else" phrase and no negation in it. REQ: FR-09, E-57.
    """
    return _has(text, ADD_MORE) and not _has(text, DONE_ELSE) and not is_negative(text)


def rest_later(text: str) -> bool:
    """"Baaki kal", "baaki baad mein", "rest tomorrow": the list is finished for this call (E-27 family).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer put the rest of the order off to a later day.
    """
    return _has(text, REST_LATER)


def asks_what_else(text: str) -> bool:
    """"Aur kya hai (naya)?" (a cross-sell opening; BUSINESS_LOGIC.md section 7).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked what else there is.
    """
    return _has(text, WHAT_ELSE)


def wants_suggestion(text: str) -> bool:
    """"Aap hi bata do kya bhejna hai", "suggest karo", "jo kam hai woh bhej do": the agent should propose lines.

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked the agent to suggest the order. REQ: FR-05, FR-06.
    """
    return _has(text, SUGGEST)


def asks_availability(text: str) -> bool:
    """"Parachute 500 ml hai kya?", "milega?", "stock mein hai?": a question about the distributor's stock (S2).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked if a product is available.
    """
    return _has(text, AVAILABILITY) or ("?" in text and _has(text, _P(r"\bstock\b", r"स्टॉक")))


def stock_statement(text: str) -> str | None:
    """Stated shelf stock: ``"enough"`` ("stock hai"), ``"low"`` ("kam hai") or None (FR-04, E51).

    A question ("Parachute ka stock hai?", "hai kya?") is about OUR stock and returns None (E-7).

    Args:
        text: Utterance.

    Returns:
        The level or None.
    """
    if asks_availability(text) or "?" in text:
        return None
    if _has(text, STOCK_FULL):
        return "enough"
    if _has(text, STOCK_LOW):
        return "low"
    return None


def states_shelf_count(text: str) -> bool:
    """A count of units already on the shelf ("Livon abhi 10 pade hain"), not an order (E51).

    The caller checks that the turn carries a number; this checks the wording only.

    Args:
        text: Utterance.

    Returns:
        Whether the words describe stock on hand and do not ask for anything this call.
    """
    return _has(text, SHELF_COUNT) and not _has(text, CURRENT_ORDER)


def is_past_claim(text: str) -> bool:
    """A statement about a past purchase ("pichhli baar 20 liye the"), not an order for this call (E59).

    Args:
        text: Utterance.

    Returns:
        Whether the words name a past time and a past purchase verb and do not ask for anything this call.
    """
    return _has(text, PAST_TIME) and _has(text, PAST_VERB) and not _has(text, CURRENT_ORDER)


def wants_removal(text: str) -> bool:
    """A request to drop a line from the order ("Saffola hata do", "Livon nahi chahiye", "Livon rehne do") (E23, E30).

    The engine removes a line only when the words also resolve to exactly one line in the cart.

    Args:
        text: Utterance.

    Returns:
        Whether removal words are present.
    """
    return _has(text, REMOVE)


def wants_cancel_order(text: str) -> bool:
    """Cancel the whole order: "order cancel kar do", "rehne do", "kuch mat bhejo", "cancel the order" (E24, E-16).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer cancelled the order (the engine checks no single product is named).
    """
    return _has(text, CANCEL_ORDER)


def declines_offer(text: str) -> bool:
    """A decline of a suggestion that contains no "no": "pehle wala hi theek hai", "next time", "rehne do" (E-31).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer kept the earlier choice.
    """
    return _has(text, DECLINE_OFFER)


def is_price_objection(text: str) -> bool:
    """"Price zyada hai", "margin kam hai", "mehenga hai" (E46).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer objected to the price or the margin.
    """
    return _has(text, PRICE_OBJECTION)


def wants_order_summary(text: str) -> bool:
    """"Order repeat karo", "kya kya likha?": a summary request, not a confirmation (E29).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked to hear the order so far.
    """
    return _has(text, ORDER_SUMMARY) and not _has(text, PAST_TIME)


def wants_repeat(text: str) -> bool:
    """"Repeat karo", "dobara bolo", "kya?", "say again": repeat the last question; nothing changes (E-30).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked the agent to say it again.
    """
    return _has(text, REPEAT_REQUEST) and not wants_order_summary(text)


def asks_total(text: str) -> bool:
    """"Total kitna hua?", "kitne ka hua sab mila ke?": the order total (E-30).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked for the total.
    """
    return _has(text, TOTAL)


def defers(text: str) -> bool:
    """"Sochke batata hoon", "kal bataunga", "I'll let you know": a decision put off, never a yes.

    Args:
        text: Utterance.

    Returns:
        Whether the retailer deferred the decision.
    """
    return _has(text, DEFER)


def wants_repeat_all(text: str) -> bool:
    """"Pichhli baar jaisa sab bhej do", "repeat my last order", "same as last time": the whole usual order (E12).

    The engine checks first that no single product is named ("Parachute pichhli baar jitna" is the per-product
    E11 case).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked for the previous order again.
    """
    return _has(text, REPEAT_ALL)


def still_wants(text: str) -> bool:
    """"Phir bhi bhej do", "send it anyway": an explicit override of an earlier "stock is full" (E58).

    Args:
        text: Utterance.

    Returns:
        Whether override words are present.
    """
    return _has(text, STILL_WANTS)


def asks_for_this_call(text: str) -> bool:
    """Words that make a turn a request for this call ("bhej do", "chahiye", "likh lo", "send").

    Args:
        text: Utterance.

    Returns:
        Whether the turn asks for something to be sent today.
    """
    return _has(text, CURRENT_ORDER)


def mentions_other_shop(text: str) -> bool:
    """An order for a different shop or branch (E41).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer spoke about another outlet.
    """
    return _has(text, OTHER_SHOP)


def asks_delivery(text: str) -> bool:
    """A delivery date or time question (E22).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked when the goods arrive.
    """
    return _has(text, DELIVERY)


# ---------------------------------------------------------------------------------------------- quantity-change words
SET_WORDS = _P(_w("total", "kar do", "kar dijiye", "make it", "set", "replace", "badal", "badlo", "sirf", "only",
                  "kul", "कर दो", "कर दीजिए", "कुल", "टोटल", "सिर्फ", "மொத்தம்", "மொத்தமா", "ஆக்குங்க", "ஆக்கு",
                  "பண்ணுங்க", "மட்டும்", "మొత్తం", "ಒಟ್ಟು", "ആകെ", "एकूण", "કુલ", "মোট", "ମୋଟ", "মুঠ"))
ADD_WORDS = _P(_w("aur", "more", "extra", "add", "plus", "aur bhi", "और", "இன்னும்", "மேலும்", "கூட", "ఇంకా",
                  "ಇನ್ನೂ", "ഇനിയും", "आणखी", "વધુ", "আরও", "ଆଉ", "আৰু"))


def new_value_choice(text: str) -> str | None:
    """The answer to "total N, or N more?" (E56): ``"add"``, ``"set"`` or None, in every call language.

    Args:
        text: Utterance.

    Returns:
        ``add`` for "aur/more/இன்னும்", ``set`` for "total/kar do/மொத்தம்", else None.
    """
    if _has(text, ADD_WORDS):
        return "add"
    if _has(text, SET_WORDS):
        return "set"
    return None


#: Change words at the read-back ("haan... Saffola hata do": E57). Hold words are handled separately.
CHANGE = _P(r"\b(lekin|but|hata\w*|remove|badal\w*|change|kam karo|kam kar do|zyada karo|badha do|instead)\b",
            r"लेकिन|हटा|बदल")


def has_change_words(text: str) -> bool:
    """True when a reply at the read-back also asks for a change ("haan... ruko, Saffola hata do": E57).

    Args:
        text: Utterance.

    Returns:
        Whether change words are present.
    """
    return _has(text, CHANGE)


# ---------------------------------------------------------------------------------------------- language requests
_LANGUAGE_NAMES = {
    "en-IN": r"(?:english|angrezi|angreji|angrezee|इंग्लिश|अंग्रेजी|அங்கிலம்|ஆங்கிலம்|ఇంగ్లీష్|ಇಂಗ್ಲಿಷ್|ഇംഗ്ലീഷ്)",
    "hi-IN": r"(?:hindi|हिंदी|हिन्दी|ஹிந்தி|హిందీ)",
    "ta-IN": r"(?:tamil|தமிழ்)", "te-IN": r"(?:telugu|తెలుగు)", "kn-IN": r"(?:kannada|ಕನ್ನಡ)",
    "ml-IN": r"(?:malayalam|മലയാളം)", "mr-IN": r"(?:marathi|मराठी)", "gu-IN": r"(?:gujarati|ગુજરાતી)",
    "bn-IN": r"(?:bangla|bengali|বাংলা)", "od-IN": r"(?:odia|oriya|ଓଡ଼ିଆ|ଓଡିଆ)", "as-IN": r"(?:assamese|asomiya|অসমীয়া)"}
_LANGUAGE_FORMS = {
    "ta-IN": [r"தமிழ்ல", r"தமிழில்", r"tamil(-| )?la"], "te-IN": [r"తెలుగులో", r"telugu lo"],
    "kn-IN": [r"ಕನ್ನಡದಲ್ಲಿ", r"kannada(dalli| dalli| li)"], "ml-IN": [r"മലയാളത്തിൽ", r"malayalathil"],
    "mr-IN": [r"मराठीत", r"marathi(t| madhe| mein| me)"], "gu-IN": [r"ગુજરાતીમાં", r"gujarati ?ma"],
    "bn-IN": [r"বাংলায়", r"bangla(y|te)"], "od-IN": [r"ଓଡ଼ିଆରେ", r"ଓଡିଆରେ", r"odia ?re"],
    "as-IN": [r"অসমীয়াত", r"asomiya ?t"], "hi-IN": [r"हिंदी में", r"हिन्दी में"],
    "en-IN": [r"इंग्लिश में", r"अंग्रेजी में", r"english-la"]}


def asks_language(text: str) -> str | None:
    """An explicit request to switch language (S1: switch immediately).

    Matches "<language> mein/me/main (hi) (baat karo/bolo)", "in <language>", "speak/talk <language>", the
    native-script forms ("தமிழ்ல பேசுங்க", "मराठीत बोला") and "angrezi/इंग्लिश में".

    Args:
        text: Utterance.

    Returns:
        The requested language code, or None.
    """
    t = fold(text)
    for code, name in _LANGUAGE_NAMES.items():
        pats = [rf"{_L}{name}\s+(?:mein|me|main|mai|ma|mien|में|la|lo|li|te|re|y)\b", rf"\bin {name}\b",
                rf"\b(?:speak|talk|continue|switch to|reply)(?: in)? {name}\b", rf"{_L}{name}\s+please\b",
                rf"{_L}{name}\s+(?:bolo|boliye|baat|बोलो|बोलिए|बात)", rf"^\s*{name}\s*$"]
        pats += [_fold_chars(p) for p in _LANGUAGE_FORMS.get(code, [])]
        if any(re.search(p, t) for p in pats):
            return code
    return None


def selection_index(text: str, n: int) -> int | None:
    """Which of n spoken options was chosen ("pehla", "doosra", "first", "second", "1", "2").

    Args:
        text: Utterance.
        n: Number of options offered.

    Returns:
        A 0-based index or None.
    """
    t = fold(text)
    words = [(r"\b(pehla|pehle wala|pehli wali|first|1st|पहला|पहले वाला|பர்ஸ்ட்|ఫస్ట్)\b", 0),
             (r"\b(doosra|dusra|doosri|dusri|second|2nd|दूसरा|दूसरी)\b", 1),
             (r"\b(teesra|tisra|teesri|third|3rd|तीसरा|तीसरी)\b", 2)]
    for pat, idx in words:
        if idx < n and re.search(pat, t):
            return idx
    return None


#: Backchannels: while the agent is speaking these are neither an interruption nor a confirmation (E34).
BACKCHANNELS = {"haan", "haa", "han", "haanji", "hanji", "ji", "jee", "achha", "acha", "accha", "theek", "thik", "hai",
                "hmm", "hm", "hmmm", "mm", "ok", "okay", "seri", "sari", "aamaa", "aama", "avunu", "sare", "houdu",
                "athe", "sheri", "ho", "bara", "barabar", "hoi", "uh", "huh", "हाँ", "हां", "जी", "अच्छा", "ठीक",
                "है", "हम्म", "ओके", "சரி", "ஆமா", "అవును", "ಹೌದು", "ശരി", "हो", "হ্যাঁ", "হয়"}
#: Words that always interrupt the agent, even alone (E33).
ALWAYS_INTERRUPT = {"nahi", "nahin", "ruko", "wait", "galat", "illa", "vaddu", "beda", "venda", "nako", "no", "stop",
                    "rukiye", "suniye", "नहीं", "रुको", "रुकिए", "सुनिए", "गलत", "இல்லை", "వద్దు", "ಬೇಡ", "വേണ്ട", "नको"}


def is_backchannel(text: str) -> bool:
    """True for a short acknowledgement with no content ("haan ji", "hmm", "theek hai", "seri").

    Args:
        text: Final transcript heard while the agent was speaking.

    Returns:
        Whether to ignore it (no interruption, no state change).
    """
    toks = [t.strip(".,!?।") for t in normalise(text).split()]
    toks = [t for t in toks if t]
    return 0 < len(toks) <= 3 and all(t in BACKCHANNELS for t in toks) and not set(toks) & ALWAYS_INTERRUPT


# ---------------------------------------------------------------------------------------------- opt-out adjudication
# A live call recorded do-not-call for "abhi mat call karo ... kal din mein 2 baje call karna": the retailer asked
# for a later call. Opt-out candidates are therefore split into three kinds before anything is recorded.
#: Words that make an opt-out permanent ("dobara", "kabhi", "aage se", "never", "aisi calls", "number hata do").
PERMANENT_OPT_OUT = _P(
    _w("dobara", "dubara", "phir se", "fir se", "aage se", "kabhi", "kabhi bhi", "ab se", "abse", "abhi se",
       "aaj se", "aaj ke baad", "hamesha ke liye", "never", "again", "anymore", "any more", "ever", "forever",
       "permanently", "from now on", "दोबारा", "फिर से", "आगे से", "कभी", "कभी भी", "अब से", "अभी से", "आज से",
       "आज के बाद", "हमेशा के लिए", "இனி", "இனிமேல்", "ఇకపై", "ఇక", "ಇನ್ನು", "ಇನ್ನುಮುಂದೆ", "ഇനി", "परत", "यापुढे",
       "હવે", "ફરી", "আর", "আবার", "ଆଉ", "আৰু"),
    r"\b(aisi|aise|ye|yeh|such|these|your)\s+(\S+\s+)?calls?\b", r"(ऐसी|ऐसे|ये|यह)\s*(कॉल|call|फोन)",
    rf"{_L}(?:mera|mere|hamara|humara|meri)\s+(?:number|no|mobile number|phone number)\s+(?:\S+\s+){{0,3}}"
    rf"(?:hata|hatao|hata do|hata dijiye|delete|remove|nikal|nikalo|nikal do){_R}",
    r"(मेरा|हमारा)\s+(नंबर|नम्बर)\s+.*(हटा|डिलीट|निकाल)", r"\b(remove|delete) my (number|name)\b",
    r"\btake (me|my number|my name) off\b", r"\bunsubscribe\b", r"\bdo not disturb\b",
    r"\b(stop|no more)\s+(these\s+|such\s+|your\s+)?calls\b", r"\bdon'?t want (these|any|such|your) calls\b",
    rf"{_CALL}\S*\s+(?:karna\s+|करना\s+)?(?:band|bandh|बंद)")
#: Words that limit a refusal to now ("abhi", "aaj", "filhaal", "right now"); "aaj se" / "ab se" are stripped first.
NOT_NOW = _P(_w("abhi", "abhee", "aaj", "is waqt", "is samay", "filhaal", "filhal", "right now", "now", "today",
                "at the moment", "अभी", "आज", "इस वक्त", "इस समय", "फिलहाल", "இப்போ", "இப்போது", "இன்னைக்கு",
                "ఇప్పుడు", "ఈరోజు", "ಈಗ", "ಇವತ್ತು", "ഇപ്പോൾ", "ഇന്ന്", "आत्ता", "અત્યારે", "આજે", "এখন", "আজ",
                "ଏବେ", "ଆଜି", "এতিয়া", "আজি"))
_FROM_NOW = _P(_w("aaj se", "ab se", "abse", "abhi se", "aaj ke baad", "from now on", "from today", "अब से", "अभी से",
                  "आज से", "आज के बाद"))
#: "Call later" words that need no call verb ("baad mein", "kisi aur din", "some other time").
LATER_WORDS = _P(_w("baad mein", "baad me", "later", "kisi aur din", "kisi aur time", "kisi aur samay",
                    "kisi aur waqt", "dusre din", "doosre din", "some other time", "another time", "another day",
                    "बाद में", "किसी और दिन", "किसी और समय", "किसी और वक्त", "दूसरे दिन", "அப்புறம்", "பிறகு",
                    "తర్వాత", "ನಂತರ", "പിന്നെ", "नंतर", "પછી", "পরে", "ପରେ", "পিছত"))
#: A positive request for a call: a call word followed (within two words) by a "do it" verb ("call karna",
#: "phone kar lena", "call பண்ணுங்க"). Negations around it are checked in code (``_call_request_spans``).
_CALL_ANY = r"(?:call|calls|phone|fon|ring|फोन|कॉल|काल|கால்|போன்|ఫోన్|కాల్|ಫೋನ್|ಕಾಲ್|ফোন|কল|ଫୋନ|କଲ)"
CALL_REQUEST = re.compile(_fold_chars(
    rf"{_L}{_CALL_ANY}\s+((?:\S+\s+){{0,2}}?)(karna|kar lena|kar dena|kar do|kijiye|kariye|karein|karen|karo|kar|"
    rf"karke|karna ji|करना|कर लेना|कर देना|कर दो|कीजिए|कीजिये|करिए|करें|करो|कर|करके|பண்ணுங்க|பண்ணுங்கள்|"
    rf"செய்யுங்க|చేయండి|ಮಾಡಿ|ചെയ്യൂ|ചെയ്യുക|करा|કરજો|કરો|করবেন|করুন|କରନ୍ତୁ|কৰিব){_R}"))
_CALL_EN = re.compile(r"\b(call|ring|phone) (me )?(back|later|tomorrow|again later|after|at|in|on|around|"
                      r"some ?time)\b|\bcall ?back\b")
_NEG_TOKENS = {"mat", "na", "nahi", "nahin", "nai", "मत", "ना", "नहीं", "नही", "band", "bandh", "बंद", "don't", "dont",
               "not", "never", "no", "stop", "না", "ନାହିଁ", "வேண்டாம்", "ବନ୍ଦ"}
#: Bare "STOP" / "UNSUBSCRIBE" replies: an opt-out on text channels only (in voice "stop" means "stop talking").
TEXT_STOP = _P(r"^\s*(stop|unsubscribe|stop all|stop messages|end)\s*[.!]*\s*$", r"^\s*(स्टॉप|बंद करो)\s*$")


def _call_request_spans(text: str) -> bool:
    """True when some call word + verb in the turn is not negated ("call karna" yes; "call mat karo" no).

    Args:
        text: Utterance.

    Returns:
        Whether a positive call request is present.
    """
    t = fold(text)
    for m in CALL_REQUEST.finditer(t):
        gap = m.group(1).split()
        before = t[:m.start()].split()[-1:]
        after = t[m.end():].split()[:2]
        if not (set(gap) | set(before) | set(after)) & _NEG_TOKENS:
            return True
    for m in _CALL_EN.finditer(t):
        if not set(t[:m.start()].split()[-2:]) & _NEG_TOKENS:
            return True
    return False


def wants_later_call(text: str) -> bool:
    """A request to be called later: "kal din mein 2 baje call karna", "baad mein", "call me tomorrow".

    Decision: any positive call request in the turn vetoes a do-not-call reading, over the first phrase winning,
    because live retailers often say "abhi mat karo" and then the time they want, in one breath.

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked for a later call.
    """
    return _call_request_spans(text) or _has(text, LATER_WORDS)


def is_not_now(text: str) -> bool:
    """A refusal limited to now ("abhi", "aaj", "filhaal"); "aaj se" / "ab se" (from now on) do not count.

    Args:
        text: Utterance.

    Returns:
        Whether a "not now" qualifier is present.
    """
    stripped = _strip(text, _FROM_NOW)
    return any(p.search(stripped) for p in NOT_NOW)


def opt_out_kind(text: str, *, text_channel: bool = False) -> str | None:
    """Classify a possible opt-out: ``permanent``, ``not_now``, ``candidate`` or None (no opt-out words).

    Rules, in order: no opt-out words -> None; a positive request for a later call or a time -> ``not_now`` (never
    an opt-out, whatever else was said); a permanence word ("dobara", "kabhi", "aage se", "never", "aisi calls",
    "number hata do") with no "not now" word -> ``permanent`` (recorded at once); a "not now" word -> ``not_now``;
    anything else ("call mat karo", "calls nahi chahiye") -> ``candidate``: the LLM adjudicates, else the agent asks.
    On text channels a bare "STOP" / "UNSUBSCRIBE" is ``permanent``.

    Decision: record only unambiguous permanent opt-outs without a question, over recording every "call mat karo",
    because a false do-not-call silently loses a customer for good, while one extra question costs a few seconds.

    Args:
        text: Utterance.
        text_channel: True for text channels (STOP keywords count).

    Returns:
        The kind, or None. REQ: C-1, C-3, CS16, S6.
    """
    stop = text_channel and _has(text, TEXT_STOP)
    if not (stop or _has(text, DNC) or _has(text, MAYBE_DNC)):
        return None
    if stop:
        return "permanent"
    if wants_later_call(text):
        return "not_now"
    not_now = is_not_now(text)
    if _has(text, PERMANENT_OPT_OUT) and not not_now:
        return "permanent"
    return "not_now" if not_now else "candidate"


#: Answers to "no more calls at all, or another time?" that pick "no more calls".
OPT_OUT_YES = _P(_w("band", "bandh", "band karo", "mat karna", "mat karo", "nahi karna", "never", "no more",
                    "permanently", "bilkul nahi", "bilkul mat", "mat hi karna", "aage se mat", "बंद", "मत करना",
                    "मत करो", "नहीं करना", "बिल्कुल नहीं", "बिल्कुल मत", "don't call", "no calls"))


def picks_permanent_opt_out(text: str) -> bool:
    """True when the answer to the opt-out question clearly chooses "no more calls" ("band karo", "mat karna").

    Args:
        text: Utterance.

    Returns:
        Whether the opt-out is confirmed in words (a bare "haan" is not: the question offered two options).
    """
    return (_has(text, OPT_OUT_YES) or _has(text, PERMANENT_OPT_OUT)) and not wants_later_call(text)


# ---------------------------------------------------------------------------------------------- live-call intents
WHY = _P(_w("kyon", "kyun", "kyu", "kyo", "kyoon", "why", "how come", "kis liye", "kisliye", "reason", "wajah",
            "kaaran", "क्यों", "क्यूं", "क्यो", "किस लिए", "वजह", "कारण", "ஏன்", "ఎందుకు", "ಯಾಕೆ", "എന്തിന്",
            "કેમ", "কেন", "କାହିଁକି", "কিয়"))
_QTY_WORDS = _P(_w("itna", "itne", "itni", "kitne", "kitna", "quantity", "qty", "many", "much", "so many", "zyada",
                   "jyada", "kam", "इतना", "इतने", "इतनी", "कितने", "कितना", "ज्यादा", "कम", "இவ்வளவு", "எத்தனை"))


def asks_why(text: str) -> bool:
    """A "why?" question ("23 hi kyon?", "ye kyun bhej rahe ho?", "why this one?"); "kyun nahi" (why not) is a yes.

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked for a reason.
    """
    return _has(text, WHY) and not _has(text, WHY_NOT)


def why_target(text: str) -> str:
    """What a "why?" is about: ``qty`` when it carries a number or a quantity word, else ``product``.

    Args:
        text: Utterance (a why-question).

    Returns:
        ``qty`` or ``product``.
    """
    return "qty" if re.search(r"\d", fold(text)) or _has(text, _QTY_WORDS) else "product"


CATALOG = _P(r"\bkya[- ]?kya\s+(hai|h|hain|milta|milega|milte|available|rakhte|bechte|products?|items?|maal|mal|"
             r"saman|samaan|aata|aate|bhejte|de sakte)\b", r"\bkaun[- ]?kaun\s+se\b",
             r"\bkaun ?se (products?|items?)\b",
             r"\bwhat (all )?(do you have|products|items|do you sell|can you send|is available)\b",
             r"\b(products?|items?|maal) (kya|kaun|konse|kaunse) (hai|h|hain)\b", r"\b(catalog|catalogue|list)\b",
             r"\b(khane|khaane|khane ka|khaane ka|food|eatable|edible)\b.*\b(item|items|cheez|chiz|wala|waala|kuch|"
             r"product|kya)\b", r"\bkuch (khane|khaane) (wala|waala|ka)\b",
             r"क्या[- ]?क्या\s*(है|हैं|मिलता|मिलेगा|रखते|आता|भेजते|products?)", r"कौन[- ]?कौन\s*से",
             r"(खाने|खाने का|खाने वाला)\s*.*(आइटम|item|चीज|वाला|कुछ|क्या)", r"कुछ खाने",
             r"என்னென்ன இருக்கு|என்ன இருக்கு|என்ன products",
             # "kya-kya tumhare paas hai?": up to three words between "kya-kya" and "hai".
             r"\bkya[- ]?kya(\s+\S+){0,3}\s+(hai|hain|h)\b", r"क्या[- ]?क्या(\s+\S+){0,3}\s+(है|हैं)")
_FOOD = _P(_w("khane", "khaane", "khana", "food", "eat", "eatable", "edible", "nashta", "breakfast", "cooking",
              "खाने", "खाना", "नाश्ता", "சாப்பிட"))


def asks_catalog(text: str) -> bool:
    """"Kya-kya hai?", "what do you have?", "kuch khane wala item?": answered from the catalogue and stock.

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked what the agent can offer.
    """
    return _has(text, CATALOG)


def catalog_filter(text: str) -> str | None:
    """A category filter for a catalogue question: ``food`` for "khane wala", else None.

    Args:
        text: Utterance.

    Returns:
        ``food`` or None.
    """
    return "food" if _has(text, _FOOD) else None


LAST_ORDERS_Q = _P(r"\b(pichhl\w*|pichl\w*|pichle|last|previous|pehle)\s+(baar|bar|time|order|dafa)\b.*\b(kya|kaun|"
                   r"kitna|kitne|what|which)\b", r"\b(kya|kaun|what|which)\b.*\b(pichhl\w*|pichl\w*|last time|"
                   r"last order|previous order|pehle)\b.*\b(order|liya|liye|li|mangaya|mangwaya|kiya|bought)\b",
                   r"\bwhat did i (order|buy) (last|before|previous)", r"\bmy (last|previous|recent) orders?\b",
                   r"पिछल\S*\s+(बार|ऑर्डर|order).*(क्या|कौन|कितना)", r"(क्या|कौन).*पिछल\S*.*(ऑर्डर|order|लिया|मंगाया|किया)",
                   r"போன (முறை|தடவை) என்ன")


def asks_last_orders(text: str) -> bool:
    """"Maine pichhli baar kya order kiya tha?": the recent orders, read from the purchase history.

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked about its previous orders (answered only after identity is verified).
    """
    return _has(text, LAST_ORDERS_Q)


FRUSTRATED = _P(r"\b(samajh|samaj|samjh)\s+(hi\s+)?(nahi|nahin|nai)\s+(rahe|rahi|raha|paa|pa)\b",
                r"\b(tum|aap)\s+(kuch\s+)?(samajh|samjh)\w*\s+(nahi|nahin)\b", r"\bkitni (baar|bar|dafa)\b",
                r"\bbaar baar\b", r"\b(you|u) (don'?t|do not|are not|aren'?t) (understand|understanding|listening)\b",
                r"\bnot listening\b", r"\bsun (hi )?nahi (rahe|rahi)\b",
                r"\bgalat (samajh|samjh|likh)\w* (rahe|rahi)\b",
                r"\bdhyan se sun\w*\b", r"समझ\s+(ही\s+)?नहीं\s+(रहे|रही|रहा|पा)", r"कितनी बार", r"बार[- ]बार",
                r"सुन\s+(ही\s+)?नहीं\s+(रहे|रही)", r"गलत\s+(समझ|लिख)\S*\s+(रहे|रही)", r"ध्यान से सुन",
                r"புரியலையா|புரிஞ்சுக்கல")


def is_frustrated(text: str) -> bool:
    """Frustration with the agent ("tum samajh nahi rahe ho", "kitni baar bolun", "you don't understand").

    Args:
        text: Utterance.

    Returns:
        Whether to apologise, restate the cart and ask what to fix (checked before a plain repeat request).
    """
    return _has(text, FRUSTRATED)


PERSONAL = _P(r"\b(tabiyat|tabiat|tabeeyat)\b", r"\b(bimar|beemar|sick|unwell|not feeling well|fever|bukhar)\b",
              r"\b(hospital|accident|death|expired|guzar|gujar|funeral|shaadi|shadi|wedding)\b",
              r"\b(pareshan|pareshaan|tension|tensed|dukhi|udaas|udas|thak gaya|thak gayi|tired|upset|stressed)\b",
              r"\bmood (kharab|off|theek nahi)\b", r"तबीयत|तबियत|बीमार|बुखार|अस्पताल|हॉस्पिटल|गुज़र|गुजर|शादी|परेशान|"
              r"टेंशन|दुखी|उदास|थक गया|थक गई|मूड")
OFF_TOPIC = _P(r"\b(cricket|match|score|weather|mausam|joke|chutkula|song|gaana|gana|movie|film|picture|news|"
               r"khabar|politics|election|chunav|recipe|loan|job|naukri|bitcoin|share market|stock market|lottery|"
               r"horoscope|rashifal)\b", r"\b(tumhari|aapki|your) (shaadi|umar|umra|age|salary|ghar|family)\b",
               r"\b(kahan se ho|where are you from|kya khaya|what did you eat|tum kaisi ho|how are you)\b",
               r"क्रिकेट|मौसम|चुटकुला|गाना|फिल्म|खबर|चुनाव|नौकरी|लोन|तुम्हारी (शादी|उम्र)|कहां से हो|क्या खाया")


#: Family words ("wife se ladai", "beta bimar", "ghar mein"): personal when the turn carries no number (no order).
FAMILY = _P(r"\b(wife|biwi|biwee|bibi|patni|husband|pati|beta|beti|bachche|bachcha|bachchon|bete|maa|mummy|papa|"
            r"pitaji|bhai|behen|bahan|family|parivaar|parivar|gharwali|gharwale|ghar wale|ghar mein)\b",
            r"पत्नी|बीवी|बीबी|पति|बेटा|बेटी|बच्चे|बच्चा|मम्मी|पापा|पिताजी|भाई|बहन|परिवार|घरवाली|घरवाले|घर में")
#: Conflict and mood words ("ladai ho gayi", "jhagda", "fight", "thak gaya hoon").
CONFLICT = _P(r"\b(ladai|ladaai|larai|jhagda|jhagada|jhagra|fight|argument|gussa|naraz|naaraz|thaka|thaki|neend)\b",
              r"लड़ाई|लडाई|झगड़ा|झगडा|गुस्सा|नाराज़|नाराज|थका|थकी|नींद")


def is_personal_share(text: str) -> bool:
    """A personal remark ("tabiyat theek nahi", "wife se ladai ho gayi"): one kind line, then back to business.

    Decision: family and conflict words count only in a turn with no number, over always, because "bhai 5 bhej do"
    is an order with a friendly address, not a personal remark.

    Args:
        text: Utterance.

    Returns:
        Whether the retailer shared something personal.
    """
    if _has(text, PERSONAL) or _has(text, CONFLICT):
        return True
    return _has(text, FAMILY) and not re.search(r"\d", text) and parse_quantity(text).value is None


def mentions_later(text: str) -> bool:
    """"Baad mein baat karunga", "later", "kisi aur din": the retailer wants to talk at another time.

    Args:
        text: Utterance.

    Returns:
        Whether a "later" phrase is present.
    """
    return _has(text, LATER_WORDS)


def is_off_topic(text: str) -> bool:
    """A request or question unrelated to the order ("cricket score?", "ek gaana sunao", "tumhari umar?").

    Args:
        text: Utterance.

    Returns:
        Whether to decline politely and steer back.
    """
    return _has(text, OFF_TOPIC)


DROP_ORDER = _P(r"\b(mat (karo|karna|bhejo|bhejna|lagao|daalo|dalo)|rehne do|rahne do|rehne dijiye|rahne dijiye|"
                r"cancel|nahi (karna|bhejna|chahiye)|order (nahi|nahin|mat)|chhodo|chhod do|don'?t (place|send)|"
                r"leave it|forget it|no order)\b", r"मत (करो|करना|भेजो|भेजना)|रहने (दो|दीजिए)|कैंसल|नहीं (करना|भेजना|"
                r"चाहिए)|छोड़ो|छोड़ दो", r"வேண்டாம்|அனுப்ப வேண்டாம்|கேன்சல்")


def wants_drop_order(text: str) -> bool:
    """At the read-back: "kuch nahi, mat karo", "rehne do", "cancel karo", "mat bhejo" (do not place the order).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked not to place the order.
    """
    return _has(text, DROP_ORDER) and not wants_later_call(text)


KEEP_WORDS = _P(_w("theek", "thik", "theek hai", "thik hai", "sahi", "sahi hai", "ok", "okay", "fine", "chalega",
                   "rehne do", "same", "wahi", "ठीक", "ठीक है", "सही", "चलेगा", "वही", "சரி", "சரியா இருக்கு"))


def says_keep(text: str) -> bool:
    """True when a clause says a value stands ("Livon 23 theek hai", "wahi sahi hai").

    Args:
        text: A clause of the utterance.

    Returns:
        Whether it keeps a value unchanged.
    """
    return _has(text, KEEP_WORDS)


ABUSE_SLURS = _P(_w("madarchod", "maderchod", "bhenchod", "behenchod", "bhanchod", "harami", "haramkhor", "haraamkhor",
                    "kutte", "kutta", "kamina", "kamine", "saala", "saale", "fuck", "fucking", "f off", "bloody fool",
                    "मादरचोद", "भेनचोद", "बहनचोद", "चूतिया", "हरामी", "हरामखोर", "कुत्ते", "कुत्ता", "कमीना", "कमीने",
                    "साला", "साले")) + _P(
    # Insults aimed at the agent or the company ("tum log bekaar ho", "bakwas service"), not at a product.
    r"\b(tum|aap|tum log|aap log|tumhari company|aapki company)\s+(log\s+)?(bekar|bekaar|nikamme|nikamma|faltu|"
    r"bakwas|ghatiya|bewakoof|bevkoof)\b", r"\b(bakwas|ghatiya|bekar|bekaar|faltu) (service|company|log)\b",
    r"(तुम|आप)\s+(लोग\s+)?(बेकार|निकम्मे|फालतू|बकवास|घटिया|बेवकूफ)", r"(बकवास|घटिया|बेकार|फालतू) (सर्विस|service|कंपनी|लोग)")
