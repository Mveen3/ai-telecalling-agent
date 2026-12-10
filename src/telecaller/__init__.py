"""Marico General Trade telecalling agent (prototype).

Package map (see docs/design/ARCHITECTURE.md section 2.14):

* ``telecaller.config`` - settings loader (``config/settings.yaml``), environment overrides and key-name checks.
* ``telecaller.data`` - workbook loader, validated schemas and the SQLite repository.
* ``telecaller.domain`` - deterministic business logic: SKU resolver, quantities, features, cart and order record,
  recommender, planner, callback times and outcome records.
* ``telecaller.dialogue`` - the dialogue engine: phases, understanding rules, language policy, templates, LLM
  prompt and tool declarations, output rails and console snapshots.
* ``telecaller.providers`` - LLM clients (Gemini primary, hedged Sarvam fallback) and a scripted offline stand-in.
* ``telecaller.speech`` - Gemini TTS for languages Sarvam Bulbul cannot speak (Assamese).
* ``telecaller.channels`` - text simulator, the Pipecat dialogue processor, the laptop WebRTC call and the hosted
  WebSocket phone call.
* ``telecaller.api`` - mock OMS and the console API.
* ``telecaller.web`` - the hosted app: pages, sign-in, phone presence, ringing and live events.
* ``telecaller.ui`` - static pages and assets (landing page, Marico console, retailer phone app).

Design rule: the LLM talks, the code decides. Prices, stock, quantities, order state and records live in
this package's deterministic, unit-tested Python, never in prompts.
"""

__version__ = "0.1.0"
