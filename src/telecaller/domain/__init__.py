"""Deterministic business logic (no LLM): the code that decides.

Modules: ``features`` (due ratios, suggestions, sanity limits), ``recommender`` (repeat list, cross-sell,
out-of-stock alternatives), ``planner`` (who to call when), ``catalog`` (SKU resolver), ``quantity``
(spoken numbers and units), ``order`` (cart and invariants I1-I10), ``callback_time`` (spoken times),
``outcomes`` (records, including escalation packets). The golden fixture
``tests/fixtures/golden_business_logic.json`` is the acceptance test for features, recommender and planner.
"""
