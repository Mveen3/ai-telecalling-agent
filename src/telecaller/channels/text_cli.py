"""Text simulator: a human plays the retailer in the terminal, against the same engine as the voice call.

Usage::

    python -m telecaller.channels.text_cli --retailer R059            # rules only, works offline
    python -m telecaller.channels.text_cli --retailer R059 --llm      # plus the LLM for open-ended turns
    python -m telecaller.channels.text_cli --retailer R059 --reset    # re-seed the demo database first
    python -m telecaller.channels.text_cli --retailer R064 --override # call despite pre-call warnings (E03)

Commands during a call: ``/state`` (phase, cart, pending question), ``/quit``; an empty line is silence (E31).
The same ``DialogueEngine`` drives the browser voice call, so anything that works here works there. This module
never holds call logic of its own: it only reads the retailer's lines and prints the agent's replies.
"""

from __future__ import annotations

import argparse
import json

from telecaller.config import key_status, load_settings
from telecaller.data.repository import SQLiteRepository
from telecaller.dialogue.engine import DialogueEngine
from telecaller.domain.planner import override_flags, precall_check
from telecaller.providers.llm import build_chain


def main() -> None:
    """Run one interactive call."""
    ap = argparse.ArgumentParser(description="Marico telecalling agent: text simulator")
    ap.add_argument("--retailer", default="R059", help="retailer ID, e.g. R059")
    ap.add_argument("--llm", action="store_true", help="use the LLM chain for open-ended turns")
    ap.add_argument("--reset", action="store_true", help="re-seed the database from the workbook first")
    ap.add_argument("--override", action="store_true",
                    help="call despite pre-call warnings (outside the preferred window, called recently); audited")
    args = ap.parse_args()
    s = load_settings()
    repo = SQLiteRepository(s.paths.resolve(s.paths.database), s.paths.resolve(s.paths.workbook), reseed=args.reset)
    llm = None
    if args.llm:
        keys = key_status(["GEMINI_API_KEY", "SARVAM_API_KEY"])
        if not any(keys.values()):
            print("Neither GEMINI_API_KEY nor SARVAM_API_KEY is set; continuing rules-only.")
        else:
            llm = build_chain(s.llm)
    engine = DialogueEngine(repo, s, llm)
    check = precall_check(repo, s, args.retailer, engine.clock())
    if not check["allowed"]:
        print("Not dialled: " + " ".join(b["message"] for b in check["blocked"]))
        return
    if check["warnings"] and not args.override:
        print("Pre-call warning: " + " ".join(w["message"] for w in check["warnings"]))
        print("Run again with --override to call anyway (recorded on the call log).")
        return
    try:
        sess, reply = engine.start(args.retailer, audit_flags=override_flags(check))
    except PermissionError as exc:
        print(f"Not dialled: {exc}")
        return
    print(f"[call {sess.call_id} to {args.retailer}, language {sess.language}]")
    print(f"AGENT: {reply.text}")
    while not reply.end:
        try:
            text = input("RETAILER: ")
        except EOFError:
            break
        if text.strip() == "/quit":
            break
        if text.strip() == "/state":
            print(json.dumps({"phase": sess.phase, "language": sess.language,
                              "cart": {k: ln.quantity for k, ln in sess.cart.lines.items()},
                              "pending": sess.pending.kind if sess.pending else None}, ensure_ascii=False))
            continue
        reply = engine.handle(sess, text)
        print(f"AGENT: {reply.text}")
    if not sess.ended:
        engine.close_dropped(sess, retry=False)  # /quit or end of input: the operator ended the call, not a drop
    if sess.cart.order:
        print(json.dumps(sess.cart.order, indent=2, ensure_ascii=False))
    print(f"[call ended: {sess.outcome}]")


if __name__ == "__main__":
    main()
