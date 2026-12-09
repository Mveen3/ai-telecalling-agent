"""Deterministic intent detection and the understanding gate (ARCHITECTURE.md section 2.4).

Code recognises the safety- and money-critical intents before any LLM call: do-not-call, a request for a person,
"are you a robot?", abuse, complaints, busy/callback, refusal, discount requests, price objections, competitor
remarks, stated shelf stock and past purchases (information, never an order), line removal, order-summary, delivery
and other-shop requests, and yes/no at the read-back. The LLM handles the open-ended remainder.
Decision (D23): rules first, over LLM intent detection, so compliance (CS16, CS10, E04) never depends on a model
noticing a phrase; these turns also cost no LLM latency, and every rule is unit-tested.

Word lists cover romanised Hindi, Devanagari, English and the main affirmatives and negatives of the other
languages; native speakers extend them (a user action).
REQ: C-1, C-3, CS02, CS06, CS08, CS09, CS10, CS16, CS19, E04, E12, E22, E23, E29, E30, E39, E41, E46-E48, E51, E53,
E58, E59.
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
# Opt-out phrasings per language (C-1, C-3); the opening tells the retailer they can say this at any time.
DNC = [r"(call|phone|फोन|कॉल)\s*(mat|na|nahi|मत|ना)\s*(karo|karna|kijiye|करो|करना|कीजिए)",
       r"\b(don'?t|do not|never|stop)\s+(call|calling|phone)", r"(dobara|phir se|फिर से|दोबारा).*(mat|मत)",
       r"\bdo not disturb\b", r"\b(calls?|phone)\s+(band|bandh)\s+(karo|kar do|kijiye|kariye)\b",
       r"(कॉल|call)\S*\s*बंद\s*कर", r"\b(aisi|aise|ye|yeh)\s+calls?\s+(mat|nahi|nahin)\b",
       r"(ऐसी|ये|यह)\s*(कॉल|call)\S*\s*(मत|नहीं)", r"\bmera number hata", r"मेरा नंबर हटा",
       r"\b(stop|no more)\s+(these\s+|such\s+)?calls?\b", r"\bdon'?t want (these|any|such|your) calls\b",
       r"\b(remove|delete) my number\b", r"\btake (me|my number) off\b", r"\bunsubscribe\b",
       r"call பண்ணாதீங்க|அழைக்க வேண்டாம்", r"call చేయకండి", r"call ಮಾಡಬೇಡಿ", r"call ചെയ്യരുത്",
       r"(call|फोन|कॉल)\s*करू\s*नका", r"(call|ફોન|કૉલ)\s*(ના|ન)\s*(કરશો|કરો|કરતા)",
       r"(call|ফোন|কল)\s*(করবেন|করবে|কোরো|করো)\s*না", r"(call|ଫୋନ|କଲ)\S*\s*(କରନ୍ତୁ|କରିବେ)\s*ନାହିଁ",
       r"(call|ফোন|কল)\s*নকৰিব"]
# A possible opt-out that could also mean "not now" ("call nahi chahiye"): confirmed before it is recorded.
MAYBE_DNC = [r"\b(calls?|phone)\s+(nahi|nahin|nai)\s+(chahiye|chahie|chaiye)\b", r"(कॉल|call)\S*\s*नहीं\s*चाहिए",
             r"\bno calls?\b", r"calls?\s*(வேண்டாம்|వద్దు|ಬೇಡ|വേണ്ട|नको|ન જોઈએ|નથી જોઈતા|চাই না|লাগবে না|"
             r"ଦରକାର ନାହିଁ|ଚାହୁଁନି|নালাগে)"]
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
# A count of units on the shelf ("abhi 10 pade hain", "sirf 2 bache hain"): information, not an order (E51).
SHELF_COUNT = [r"\b(pad[ae]y?|padi|bach[ae]y?|bachi|rakh[ae]|rakhi|left|remaining|in stock|on the shelf)\b",
               r"पड़े|पड़ा|पड़ी|बचे|बचा|बची|रखे|रखा"]
# Words that make a turn a request for this call, so a count or a past quantity in it is meant as an order.
CURRENT_ORDER = [r"\b(bhej ?do|bhejo|bhejna|bhej dena|bhej dijiye|chahiye|chaiye|de ?do|de dena|likh ?lo|likho|"
                 r"kar ?do|is baar|send|need|want|this time)\b", r"भेज दो|भेजो|भेजना|चाहिए|दे दो|लिख लो|इस बार"]
PAST_TIME = [r"\b(pichhl\w*|pichl\w*|pichle|last time|previous)\b", r"पिछल"]
PAST_VERB = [r"\b(li(ye|ya|i) th[aei]|mangwa(ye|ya|yi) th[aei]|manga(ye|ya|yi) th[aei]|took|ordered|bought)\b",
             r"लिए थे|लिया था|ली थी|मंगवाए थे|मंगवाया था"]
REMOVE = [r"\b(hata\w*|remove|nikal\w*|cancel|nahi chahiye|mat bhej\w*)\b", r"हटा|निकाल|कैंसल|नहीं चाहिए|मत भेज"]
PRICE_OBJECTION = [r"\b(price|rate|daam|dam|keemat|kimat|mrp)\b.*\b(zyada|jyada|jada|adhik|high|bahut)\b",
                   r"\b(mehenga|mehnga|mahanga|expensive|costly)\b", r"\bmargin\b.*\b(kam|kum|low|nahi)\b",
                   r"(रेट|कीमत|दाम).*(ज़्यादा|ज्यादा)", r"महंगा|मार्जिन.*कम"]
# "Same as last time for everything" (E12): no product named, a past marker plus "all" or "repeat the order".
REPEAT_ALL = [r"\b(sab|sabhi|saara|sara|everything|all)\b.*\b(pichhl\w*|pichl\w*|last time|previous)\b",
              r"\b(pichhl\w*|pichl\w*|last time|previous)\b.*\b(sab|sabhi|saara|sara|everything|all)\b",
              r"\b(pichhl\w*|pichl\w*|last|previous|purana|wahi)\s+(wala\s+)?order\b.*\b(repeat|dohra\w*|phir|fir|"
              r"wapas|bhej\w*|same|again)\b", r"\b(repeat|same)\b.*\b(last|previous|pichhl\w*)\s+order\b",
              r"\bsame as last time\b", r"\bsame order\b", r"सब.*पिछल|पिछल.*सब", r"पिछला order.*(फिर|दोबारा|repeat)",
              r"वही order", r"போன முறை.*எல்லாம்|எல்லாம்.*போன முறை"]
# "Phir bhi bhej do": the retailer knows the shelf is full and still wants the quantity (E58).
STILL_WANTS = [r"\b(phir bhi|fir bhi|tab bhi|still|anyway|even so|regardless)\b", r"फिर भी|तब भी"]
ORDER_SUMMARY = [r"\b(order (repeat|dohra\w*|bata\w*|suna\w*|padh\w*|read)|repeat (the |my )?order|"
                 r"kya kya (likha|liya|order)|what did i order|read (it|the order) back|ab tak ka order)\b",
                 r"ऑर्डर (दोहरा|बता|सुना)|क्या क्या लिखा"]
OTHER_SHOP = [r"\b(doosr[iea]|dusr[iea]|another|other|second) (dukaan|dukan|shop|branch|outlet|store)\b",
              r"दूसरी दुकान"]
DELIVERY = [r"\b(delivery|deliver|kab (tak )?(aayega|aaega|aayegi|milega|milegi|pahunchega|aa jayega)|maal kab)\b",
            r"डिलीवरी|कब (तक )?(आएगा|मिलेगा)"]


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
    """A request to drop a line from the order ("Saffola hata do", "Livon nahi chahiye") (E23, E30).

    The engine removes a line only when the words also resolve to exactly one line in the cart.

    Args:
        text: Utterance.

    Returns:
        Whether removal words are present.
    """
    return _has(text, REMOVE)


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
