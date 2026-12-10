# ADR 0023: LLM understanding for high-stakes turns, a context pack, and a pre-call brief

- **Status:** Accepted, 2026-12-10. Extends ADR 0009 (code rails) and ADR 0018 (Gemini primary).
- **Decision ID:** D29

## Context

A live Hindi test call showed where the rules-first engine (D23) understands too little:
- "ए सुनो, अभी मत call करो ... कल दिन में call करना 2 बजे" was recorded as **do-not-call**: the opt-out pattern fired on "मत call करो", although the retailer asked for a call tomorrow at 14:00.
- Questions ("23 hi kyon?", "क्या-क्या है?", "पिछली बार क्या लिया था?") got "voice not clear" or changed the cart.
- When the LLM did answer an open turn, it saw only the call state, so it could not answer catalogue, price or history questions, and the grounding rail blocked facts it was never given.

## Decision

1. **Opt-outs are split three ways** in `understanding.opt_out_kind`: `permanent` ("aaj se call mat karna", "dobara mat karna", STOP on text), `not_now` ("abhi mat karo", or any opt-out phrase together with a later time or a positive call request), and `candidate` (ambiguous, e.g. a bare "call mat karo"). Only `permanent` is recorded at once.
2. **The LLM adjudicates a candidate** (`DialogueEngine._adjudicate`). It gets one structured request through the normal hedged chain, with no tools, and returns `{"acts": [...], "confidence": c}` (`prompts.understanding_prompt`). Code checks the answer before it is used: unknown act types are dropped, a quantity is kept only if the retailer said it, a SKU only if the resolver finds it in the words, and the whole answer is ignored below `llm.adjudication_min_confidence` (0.7). `llm.adjudicate: false` turns the step off.
3. **Without an LLM, or with an answer that fails these checks**, the agent asks two options: "no calls at all, or another time?". A bare "yes" to that question asks once more. A later time books a callback.
4. **Data questions are answered by code before the pending question** (`_data_question`): why this quantity (`recommender.explain_quantity`), why this product (`explain_product`), the catalogue in stock (optionally food only), and the last orders (only after identity, CS15). A question never changes the cart.
5. **Context pack** (`prompts.build_context`, built once per call). It holds the retailer, per-SKU history, due SKUs with suggested quantities, cross-sell candidates with reason codes, the in-stock catalogue (at most 6 per category, 10 rows), open callbacks and open complaints. It is rendered into the system prompt as "Facts (JSON)"; history appears only after identity. The grounding rail allows exactly the numbers and brands the prompt showed. Because the number rail is now wider, the action-claim rail also catches "likh diya/लिख दिया".
6. **Pre-call brief** (`dialogue/brief.py`). When a call starts with an LLM, the strongest model (`gemini-3.1-pro-preview`, `LLM_BRIEF_MODEL`, `off` to disable) writes an advisory brief once, in the background, from the same facts. It covers a headline, the candidate to lead with, talking points, objections and things to avoid. Code validates it: the lead SKU must be one of the code's candidates, and any sentence with a number that is not in the facts is dropped. Once ready, the brief is added to the live prompt and shown on the console. Live turns stay on Flash for latency.

## Why

- **The costly mistake is recording do-not-call.** A false opt-out loses the retailer for good, while a clarifying question costs one turn. So the rules record an opt-out only when the words leave no doubt, and the model or a question settles the rest.
- **Code still decides.** The model classifies; code checks the result and runs the action. This keeps the D10/D23 guarantee that no model output changes state unchecked.
- **Answers come from the facts.** The pack gives the model what a sales rep would have on screen. Ungrounded figures stay blocked.
- **The brief buys reasoning without latency.** A slow, strong model runs once per call while the phone rings. The per-turn model stays fast.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| Widen the opt-out regex only | Hindi phrasing is open-ended ("abhi rehne do, kal karna"); no list separates "never" from "not now" reliably |
| Let the LLM call `set_do_not_call` itself | A model's tool call would change a compliance record unchecked |
| Strongest model on every turn | 3-10 s per turn on a voice call |
| Give the LLM the whole workbook | Large prompts, slower turns, and ungrounded mixing of other retailers' data |

## Trade-offs and risks

- An extra LLM request on ambiguous opt-outs (about 0.8 s). Mitigation: only for the `candidate` kind; rules handle the clear cases.
- A wider number allowlist could let a wrong figure through if it happens to occur in the pack. Mitigation: the action-claim and promise rails still apply, and state changes come only from code.

## Revisit if

- Audio replay shows the `candidate` bucket holds more than 10% of real opt-out turns (add rules), or adjudication disagrees with human labels on more than 10%.
