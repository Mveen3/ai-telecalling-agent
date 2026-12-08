"""Marico General Trade telecalling agent (prototype).

Package map (see docs/ARCHITECTURE.md section 2.14):

* ``telecaller.config`` - settings loader (``config/settings.yaml``) and key-name checks.
* ``telecaller.data`` - workbook loader, validated schemas and the SQLite repository.
* ``telecaller.domain`` - deterministic business logic: resolver, quantities, stock, cart, recommender, planner.
* ``telecaller.dialogue`` - phase state machine, tools, rails and the LLM loop.
* ``telecaller.providers`` - LLM, STT and TTS provider clients with offline mocks.
* ``telecaller.channels`` - text simulator and browser voice call.
* ``telecaller.api`` - mock OMS and ops-console API.

Design rule: the LLM talks, the code decides. Prices, stock, quantities, order state and records live in
this package's deterministic, unit-tested Python, never in prompts.
"""

__version__ = "0.1.0"
