"""Text simulator: a human plays the retailer in the terminal (milestone M4).

Usage::

    python -m telecaller.channels.text_cli --retailer R059            # rules only, works offline
    python -m telecaller.channels.text_cli --retailer R059 --llm      # plus the LLM for open-ended turns
    python -m telecaller.channels.text_cli --retailer R059 --reset    # re-seed the demo database first

Commands during a call: ``/state`` (phase, cart, pending question), ``/quit``.
The same ``DialogueEngine`` drives the browser voice call, so anything that works here works there.
"""

from __future__ import annotations

import argparse
import json

from telecaller.config import key_status, load_settings
from telecaller.data.repository import SQLiteRepository
from telecaller.dialogue.engine import DialogueEngine
from telecaller.providers.llm import build_chain


def main() -> None:
    """Run one interactive call."""
    ap = argparse.ArgumentParser(description="Marico telecalling agent: text simulator")
    ap.add_argument("--retailer", default="R059", help="retailer ID, e.g. R059")
    ap.add_argument("--llm", action="store_true", help="use the LLM chain for open-ended turns")
    ap.add_argument("--reset", action="store_true", help="re-seed the database from the workbook first")
    args = ap.parse_args()
    s = load_settings()
    repo = SQLiteRepository(s.paths.resolve(s.paths.database), s.paths.resolve(s.paths.workbook), reseed=args.reset)
    llm = None
    if args.llm:
        if not key_status(["SARVAM_API_KEY"])["SARVAM_API_KEY"]:
            print("SARVAM_API_KEY is not set; continuing rules-only.")
        else:
            llm = build_chain(s.llm)
    engine = DialogueEngine(repo, s, llm)
    try:
        sess, reply = engine.start(args.retailer)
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
    if sess.cart.order:
        print(json.dumps(sess.cart.order, indent=2, ensure_ascii=False))
    print(f"[call ended: {sess.outcome}]")


if __name__ == "__main__":
    main()
