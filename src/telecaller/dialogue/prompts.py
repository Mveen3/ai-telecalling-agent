"""System prompt and tool declarations for the LLM path (open-ended turns only).

No business logic lives here (prices, stock and quantities come from code); the prompt only tells the model
how to sound and which tool expresses which intent. Decision: one short prompt rebuilt each turn from the
call state, instead of a long static prompt, so the model sees the current phase, cart and language and the
token count stays small (lower latency and cost).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from telecaller.dialogue.engine import DialogueEngine, Session

LANGUAGE_NAMES = {"hi-IN": "Hindi (Devanagari script, English product names in Latin script)", "en-IN": "English",
                  "ta-IN": "Tamil (Tamil script)", "te-IN": "Telugu", "kn-IN": "Kannada", "ml-IN": "Malayalam",
                  "mr-IN": "Marathi", "gu-IN": "Gujarati", "bn-IN": "Bengali", "od-IN": "Odia", "as-IN": "Assamese"}

TOOLS: list[dict[str, Any]] = [
    {"name": "update_order_line", "description": "The retailer asked to order, change or remove a product.",
     "parameters": {"type": "object", "properties": {"product_words": {"type": "string"}, "qty": {"type": "integer"},
                                                     "action": {"type": "string", "enum": ["add", "set", "remove"]}},
                    "required": ["product_words"]}},
    {"name": "schedule_callback", "description": "The retailer wants a call later.",
     "parameters": {"type": "object", "properties": {"time_text": {"type": "string"}}, "required": ["time_text"]}},
    {"name": "log_complaint", "description": "The retailer complains about a previous order.",
     "parameters": {"type": "object", "properties": {"description": {"type": "string"}}, "required": ["description"]}},
    {"name": "escalate_to_human", "description": "The retailer wants to speak to a person.",
     "parameters": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}},
    {"name": "set_do_not_call", "description": "The retailer asks never to be called again.",
     "parameters": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}},
    {"name": "end_call", "description": "The conversation is over.",
     "parameters": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}},
]


def system_prompt(engine: DialogueEngine, sess: Session) -> str:
    """Build the per-turn system prompt from the call state.

    Args:
        engine: The engine (repository access).
        sess: The call.

    Returns:
        The prompt.
    """
    r = engine.repo.retailer(sess.retailer_id)
    cart = ", ".join(f"{engine.repo.product(k).display_name} x{ln.quantity}" for k, ln in sess.cart.lines.items())
    offered = ", ".join(engine.repo.product(k).display_name for k in sess.offered)
    # The persona follows the active voice preset: the name the retailer hears and the grammatical gender of
    # first-person verbs (Hindi "कर रही हूँ" for a female voice, "कर रहा हूँ" for a male voice) must match the voice.
    grammar = "feminine" if sess.gender == "female" else "masculine"
    return (
        f"You are {sess.agent_name}, a warm, concise Marico sales assistant on a phone call with a kirana retailer. "
        f"You speak with a {sess.gender} voice: use {grammar} first-person verb forms wherever the language marks "
        "gender (for example Hindi). You are an AI "
        "and say so if asked. Reply in " + LANGUAGE_NAMES.get(sess.language, "the retailer's language") + ". "
        "Mirror the retailer: answer Hinglish in Hinglish. At most two short sentences and one question. "
        "Never state a number, price, stock level or product that is not given below or said by the retailer. "
        "Never promise discounts, schemes, free goods, credit or delivery dates. Never claim you noted, added or "
        "booked anything: call a tool instead. If unsure what the retailer meant, ask them to repeat. "
        "You know only the call state below: for anything else (company details, offices, product benefits, "
        "health effects, delivery status, account balance) say you do not have that information and that a sales "
        "representative will call back; never guess. "
        f"Call phase: {sess.phase}. Shop: {r.retailer_name}, {r.city} (identity verified: "
        f"{sess.phase not in ('OPENING',)}). Cart: {cart or 'empty'}. Offered this call: {offered or 'nothing'}."
    )
