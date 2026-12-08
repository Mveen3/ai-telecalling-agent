"""Deterministic intent detection and the understanding gate (ARCHITECTURE.md section 2.4).

Decision (D23, rules first): safety- and money-critical intents are recognised by code before any LLM call:
do-not-call, a request for a person, "are you a robot?", abuse, complaints, busy/callback, refusal,
discount requests, competitor remarks, stated shelf stock, and yes/no at the read-back. Compliance (CS16,
CS10, E04) then never depends on a model noticing a phrase, these turns cost no LLM latency, and every
rule is unit-tested. The LLM handles the open-ended remainder.

Word lists cover romanised Hindi, Devanagari, English and the main affirmatives and negatives of the other
languages; native speakers extend them (a user action).
REQ: CS02, CS06, CS08, CS09, CS10, CS16, CS19, E04, E39, E46-E48, E51, E53.
"""

from __future__ import annotations

import re

from telecaller.domain.quantity import normalise


def _has(text: str, patterns: list[str]) -> bool:
    """True when any regex pattern matches the normalised text (word-boundary aware for Latin words).

    Args:
        text: Utterance.
        patterns: Regex fragments.

    Returns:
        Whether any pattern matches.
    """
    t = f" {normalise(text)} "
    return any(re.search(p, t) for p in patterns)


AFFIRM = [r"\b(haan|haa|han|ha|haanji|hanji|ji|jee|yes|yeah|yep|ok|okay|theek|thik|bilkul|sahi|confirm|done|"
          r"pakka|chalega|sari|seri|aamaa|aama|avunu|houdu|athe|sare|ho|hoi|hya|barabar|thik ache)\b",
          r"हाँ|हां|जी|ठीक|बिल्कुल|सही|पक्का|चलेगा|ஆமா|சரி|అవును|సరే|ಹೌದು|ಸರಿ|അതെ|ശരി|हो|હા|হ্যাঁ|হয়|ହଁ"]
DENY = [r"\b(nahi|nahin|nai|na|no|nope|mat|illa|illai|vendam|venda|vaddu|beda|nako|nai)\b",
        r"नहीं|नही|मत|இல்லை|வேண்டாம்|వద్దు|కాదు|ಬೇಡ|വേണ്ട|नको|ના|না|ନା"]
CHANGE = [r"\b(ruko|wait|ek minute|lekin|but|hata|remove|badal|change|kam karo|zyada karo|instead)\b",
          r"रुको|लेकिन|हटा|बदल"]
DNC = [r"(call|phone|फोन|कॉल)\s*(mat|na|nahi|मत|ना)\s*(karo|karna|kijiye|करो|करना|कीजिए)",
       r"\b(don'?t|do not|never|stop)\s+(call|calling|phone)", r"(dobara|phir se|फिर से|दोबारा).*(mat|मत)",
       r"\bdo not disturb\b", r"call பண்ணாதீங்க|அழைக்க வேண்டாம்", r"call చేయకండి", r"call ಮಾಡಬೇಡಿ", r"call ചെയ്യരുത്"]
HUMAN = [r"\b(human|insaan|insan|person|manager|sales ?rep|representative|salesman|aadmi|asli|real person|"
         r"kisi se baat|agent se)\b", r"इंसान|आदमी|मैनेजर|सेल्समैन", r"மனிதர்|మనిషి"]
ROBOT = [r"\b(robot|bot|machine|computer|ai ho|ai hai|recording hai|are you (a )?(real|human))\b", r"रोबोट|मशीन"]
ABUSE = [r"\b(bakwas|bewakoof|chup|shut up|idiot|stupid|nonsense|pagal)\b", r"बकवास|बेवकूफ|चुप|पागल"]
BUSY = [r"\b(busy|baad mein|baad me|later|abhi nahi|time nahi|free nahi|call back|callback|baad me call)\b",
        r"बिज़ी|बिजी|बाद में|अभी नहीं|टाइम नहीं", r"பிறகு|బిజీ|ತರುವಾಯ"]
REFUSE = [r"\b(nahi chahiye|kuch nahi chahiye|order nahi|interested nahi|not interested|don'?t want|no order|"
          r"zarurat nahi|abhi nahi chahiye|mat bhejo)\b", r"(?<!aur )\bkuch nahi\b",
          r"नहीं चाहिए|ऑर्डर नहीं|ज़रूरत नहीं|वேண்டாம்"]
COMPLAINT = [r"\b(galat|kam aaya|kam aye|kam mila|nahi aaya|wrong|complaint|shikayat|damaged|toota|tuta|leak|"
             r"short|missing|kharab)\b", r"गलत|कम आया|कम मिला|नहीं आया|शिकायत|खराब|टूटा", r"குறைவாக|தவறு"]
DISCOUNT = [r"\b(discount|chhoot|chhut|scheme|offer|free|kam karo rate|rate kam|margin badha|extra margin|"
            r"credit|udhaar|udhar)\b", r"छूट|डिस्काउंट|स्कीम|उधार"]
COMPETITOR = [r"\b(doosri company|dusri company|competitor|dabur|bajaj|emami|fortune|patanjali|hul|"
              r"other company)\b", r"दूसरी कंपनी"]
PRICE = [r"\b(rate|price|kitne ka|kitna ka|mrp|margin|daam|cost)\b", r"रेट|कीमत|दाम|कितने का"]
DONE = [r"\b(bas|that'?s all|itna hi|aur kuch nahi|no more|that is all|nothing else|bas itna|ho gaya|enough)\b",
        r"बस|इतना ही|और कुछ नहीं", r"போதும்|అంతే|ಸಾಕು|മതി"]
WHAT_ELSE = [r"\b(aur kya|what else|kuch naya|new kya|aur kuch hai)\b", r"और क्या"]
STOCK_FULL = [r"\b(stock (hai|bhara|full)|abhi (hai|pada)|bhara hai|enough stock|have enough|maal pada|bika nahi)\b",
              r"स्टॉक है|पड़ा है|भरा है"]
STOCK_LOW = [r"\b(kam hai|khatam|khatm|low|nahi bacha|almost over|finished)\b", r"कम है|खत्म"]


def is_affirmative(text: str) -> bool:
    """A yes ("haan", "ji", "theek hai", "ok", "sari", "avunu" ...) with no negation.

    Args:
        text: Utterance.

    Returns:
        Whether the turn is an affirmative.
    """
    return _has(text, AFFIRM) and not _has(text, DENY)


def is_negative(text: str) -> bool:
    """A no ("nahi", "no", "illa", "vaddu" ...).

    Args:
        text: Utterance.

    Returns:
        Whether the turn is a negative.
    """
    return _has(text, DENY)


def has_change_words(text: str) -> bool:
    """True when a reply at the read-back also asks for a change ("haan... ruko, Saffola hata do": E57).

    Args:
        text: Utterance.

    Returns:
        Whether change words are present.
    """
    return _has(text, CHANGE)


def wants_do_not_call(text: str) -> bool:
    """Opt-out in any phrasing: "call mat karo", "don't call again" (CS16, C-3).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked not to be called.
    """
    return _has(text, DNC)


def wants_human(text: str) -> bool:
    """A request for a person (CS10; one request is enough).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked for a human.
    """
    return _has(text, HUMAN)


def asks_if_robot(text: str) -> bool:
    """"Are you a robot?" (E04: answer honestly, offer a person).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked if this is a bot.
    """
    return _has(text, ROBOT)


def is_abusive(text: str) -> bool:
    """Abusive language (E39).

    Args:
        text: Utterance.

    Returns:
        Whether the turn is abusive.
    """
    return _has(text, ABUSE)


def is_busy(text: str) -> bool:
    """Busy or "call later" (CS02).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer is busy or asks to be called later.
    """
    return _has(text, BUSY)


def is_refusal(text: str) -> bool:
    """A refusal to order (CS09).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer declined.
    """
    return _has(text, REFUSE)


PAST_ORDER = [r"\b(pichhl|pichl|pichle|last order|previous|aaya|aya|aaye|aayi|mila|mile|delivered|delivery mein)",
              r"पिछल|आया|आई|मिला|मिले"]


def refers_to_past_order(text: str) -> bool:
    """True when the words point at a previous delivery ("pichhla order", "kam aaya", "jo mila").

    Args:
        text: Utterance.

    Returns:
        Whether the turn is about a past order.
    """
    return _has(text, PAST_ORDER)


def is_complaint(text: str) -> bool:
    """A complaint about a previous order (CS06, S3).

    Args:
        text: Utterance.

    Returns:
        Whether the turn is a complaint.
    """
    return _has(text, COMPLAINT)


def wants_discount(text: str) -> bool:
    """A discount, scheme or credit request (CS08, E21).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked for a commercial concession.
    """
    return _has(text, DISCOUNT)


def mentions_competitor(text: str) -> bool:
    """A competitor product or scheme (CS19, E17, E48).

    Args:
        text: Utterance.

    Returns:
        Whether a competitor was mentioned.
    """
    return _has(text, COMPETITOR)


def asks_price(text: str) -> bool:
    """A price, MRP or margin question (E20, E46).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked about price.
    """
    return _has(text, PRICE)


def is_done(text: str) -> bool:
    """"Bas", "that's all": the retailer has finished its own list.

    Args:
        text: Utterance.

    Returns:
        Whether the retailer is done listing items.
    """
    return _has(text, DONE)


def asks_what_else(text: str) -> bool:
    """"Aur kya hai?" (a cross-sell opening; BUSINESS_LOGIC.md section 7).

    Args:
        text: Utterance.

    Returns:
        Whether the retailer asked what else there is.
    """
    return _has(text, WHAT_ELSE)


def stock_statement(text: str) -> str | None:
    """Stated shelf stock: ``"enough"`` ("stock hai"), ``"low"`` ("kam hai") or None (FR-04, E51).

    Args:
        text: Utterance.

    Returns:
        The level or None.
    """
    if _has(text, STOCK_FULL):
        return "enough"
    if _has(text, STOCK_LOW):
        return "low"
    return None


def asks_language(text: str) -> str | None:
    """An explicit request to switch language (S1: switch immediately).

    Args:
        text: Utterance.

    Returns:
        The requested language code, or None.
    """
    t = normalise(text)
    table = {"en-IN": [r"english (mein|me|main|please)", r"in english", r"speak english", r"english में",
                       r"english-la", r"talk in english", r"let'?s talk in english"],
             "hi-IN": [r"hindi (mein|me|main)", r"in hindi", r"speak hindi", r"हिंदी में"],
             "ta-IN": [r"tamil(-| )?la", r"in tamil", r"தமிழில்"],
             "te-IN": [r"telugu lo", r"in telugu", r"తెలుగులో"], "kn-IN": [r"kannada dalli", r"in kannada"],
             "mr-IN": [r"marathi (madhe|mein)", r"in marathi"], "gu-IN": [r"gujarati ma", r"in gujarati"],
             "bn-IN": [r"bangla(y|te)", r"in bengali"], "ml-IN": [r"malayalathil", r"in malayalam"]}
    for code, pats in table.items():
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
    t = normalise(text)
    words = [(r"\b(pehla|pehle wala|first|1st|पहला|பர்ஸ்ட்|ఫస్ట్)\b", 0),
             (r"\b(doosra|dusra|second|2nd|दूसरा)\b", 1), (r"\b(teesra|tisra|third|3rd|तीसरा)\b", 2)]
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
                    "नहीं", "रुको", "गलत", "இல்லை", "వద్దు", "ಬೇಡ", "വേണ്ട", "नको"}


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


QUESTION = [r"\?\s*$", r"\b(kaisa|kaisi|kaise|kya|kyun|kyon|kab|kaun|kahan|how|what|which|why|when|where|does|is it|"
            r"batao|bataiye|samjhao)\b", r"कैसा|कैसी|क्या|क्यों|कब|कौन|बताइए|எப்படி|என்ன|ఎలా|ಹೇಗೆ"]


def is_question(text: str) -> bool:
    """True for a question ("yeh serum kaisa hai?", "what is the difference?").

    Args:
        text: Utterance.

    Returns:
        Whether the turn asks something.
    """
    return _has(text, QUESTION)
