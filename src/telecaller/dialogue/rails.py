"""Output rails for free LLM text (decision D10). Template replies never need them; LLM replies always do.

Each rail answers one failure seen in the LLM tool-calling spike or required by policy:
* grounding: every number must come from this call's facts (cart, offered SKUs' prices, the retailer's words);
* SKU mention: no brand the code has not surfaced (counters LLM popularity bias);
* action claim: no "noted / added / confirmed / booked" unless a tool really changed state (spike case E51);
* greeting: no re-greeting mid-call (seen in the spike);
* promises: no discount, free goods, scheme or delivery promise (I7);
* length: at most about 40 words (one or two short sentences).
A blocked reply is replaced by a scripted repair question, and the block is logged as a move.
"""

from __future__ import annotations

import re

# Decision: the action-claim rail is the guard for a claimed cart change, over the number rail, because the number
# rail now allows every figure the context pack showed the model (a quoted price or pack size is legitimate).
BRANDS = ("parachute", "saffola", "livon", "set wet", "setwet", "nihar")
ACTION_CLAIM = re.compile(r"\b(noted|note kar (liya|diya)|add kar (diya|di)|added|kar diya|confirm (ho gaya|kar diya)|"
                          r"order (ho gaya|placed|confirmed)|bhej diya|booked|scheduled|"
                          r"likh (diya|diye|di|liya|liye|li)|"
                          r"written down)\b|नोट कर|कर दिया|हो गया|लिख (दिया|दिए|दी|लिया|लिए|ली)",
                          re.IGNORECASE)
GREETING = re.compile(r"\b(namaste|namaskar|namaskaram|vanakkam|hello|good (morning|evening))\b|नमस्ते|வணக்கம்",
                      re.IGNORECASE)
PROMISE = re.compile(r"\b(discount|free|scheme|offer|cashback|guarantee|deliver(y)? (by|kal|tomorrow))\b|छूट|मुफ्त",
                     re.IGNORECASE)


def check_reply(text: str, allowed: dict[str, set[str]], had_state_change: bool) -> tuple[bool, str | None]:
    """Run every output rail on an LLM reply.

    Args:
        text: The LLM's reply.
        allowed: ``{"numbers": {...}, "brands": {...}}`` built from the call state.
        had_state_change: True when a tool changed state this turn (allows action words).

    Returns:
        (ok, reason) where reason names the first rail that blocked the reply.
    """
    if not text or not text.strip():
        return False, "empty"
    if len(text.split()) > 40:
        return False, "too_long"
    for n in re.findall(r"\d+", text):
        if n not in allowed.get("numbers", set()):
            return False, "ungrounded_number"
    low = text.lower()
    for b in BRANDS:
        if b in low and b.replace(" ", "") not in {x.replace(" ", "") for x in allowed.get("brands", set())}:
            return False, "unsurfaced_sku"
    if not had_state_change and ACTION_CLAIM.search(text):
        return False, "action_claim"
    if GREETING.search(text):
        return False, "regreet"
    if PROMISE.search(text):
        return False, "promise"
    return True, None
