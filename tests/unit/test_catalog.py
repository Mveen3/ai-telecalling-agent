"""SKU resolver: every ambiguity set, brand near-misses and the Saffola Gold rule (milestone M2).

REQ: FC-03, CS12, E14, E18, I3, D21.
"""

from __future__ import annotations

import pytest

from telecaller.data.repository import SQLiteRepository
from telecaller.domain.catalog import resolve_sku

RESOLVED = [
    ("Parachute 500 ml ke 15 pieces", "P001"),
    ("Parachute coconut oil 200 ml", "P002"),
    ("Parachute 1 litre", "P003"),
    ("Parachute Advanced Aloe Vera", "P005"),
    ("Parachute jasmine wala", "P004"),
    ("Saffola Gold 1 litre", "P006"),
    ("Saffola Gold 5 litre", "P007"),
    ("Saffola Active", "P008"),
    ("Saffola oats 500 gram", "P009"),
    ("oats 1 kg", "P010"),
    ("masala oats", "P011"),
    ("Livon serum 100 ml", "P012"),
    ("Libon serum 50 ml wala ek darjan", "P013"),   # STT near-miss "Libon"
    ("Set Wet gel", "P014"),
    ("setwet deo", "P015"),
    ("Parachute hair cream", "P016"),
    ("Nihar 200 ml", "P017"),
    ("निहाल का 500 ml वाला बीज भेज दो", "P018"),     # STT near-miss "निहाल"
    ("Safola Gold 1 L के 10 packs भेज दो", "P006"),  # STT near-miss "Safola"
    ("Saffona Active के 2 box", "P008"),             # STT near-miss "Saffona"
    ("Saffola honey", "P019"),
    ("peanut butter", "P020"),
    ("पैराशूट 500 ml", "P001"),
]


@pytest.mark.parametrize(("text", "sku"), RESOLVED)
def test_E18_resolves_brand_variants_and_near_misses(repo: SQLiteRepository, text: str, sku: str) -> None:
    """Exact names, native scripts and STT near-misses resolve to one SKU. REQ: E18."""
    r = resolve_sku(repo, text)
    assert (r.status, r.sku) == ("RESOLVED", sku), (text, r)


AMBIGUOUS = [
    ("Parachute 200 ml", {"P002", "P004", "P005"}),          # CS12
    ("Parachute small bottle", {"P002", "P004", "P005"}),    # CS12 wording
    ("Parachute", {"P001", "P002", "P003", "P004", "P005", "P016"}),
    ("500 ml wala", {"P001", "P018"}),
    ("Saffola 1 litre", {"P006", "P008"}),
    ("Livon serum", {"P012", "P013"}),
    ("Nihar coconut oil", {"P017", "P018"}),
    ("Saffola oats", {"P009", "P010"}),
    ("Set Wet", {"P014", "P015"}),
]


@pytest.mark.parametrize(("text", "skus"), AMBIGUOUS)
def test_CS12_every_ambiguity_set_is_clarified(repo: SQLiteRepository, text: str, skus: set[str]) -> None:
    """A family with several packs is never guessed: the full ambiguity set is returned. REQ: CS12, I3."""
    r = resolve_sku(repo, text)
    assert r.status == "AMBIGUOUS" and set(r.candidates) == skus, (text, r)


def test_CS12_ambiguity_orders_bought_before_first(repo: SQLiteRepository) -> None:
    """R002 buys all three Parachute 200 ml SKUs, so history cannot resolve them; options stay ordered."""
    r = resolve_sku(repo, "Parachute small bottle", retailer_id="R002")
    assert r.status == "AMBIGUOUS" and set(r.candidates) == {"P002", "P004", "P005"}


def test_E14_saffola_gold_10_litre_is_a_measure(repo: SQLiteRepository) -> None:
    """10 litres is a volume: ask 10 x 1 L or 2 x 5 L. REQ: E14."""
    r = resolve_sku(repo, "Saffola Gold 10 litre")
    assert r.status == "MEASURE" and set(r.candidates) == {"P006", "P007"} and r.volume == 10


def test_D21_saffola_gold_default_only_for_single_pack_buyers(repo: SQLiteRepository) -> None:
    """R064 buys only the 1 L, R022 only the 5 L: each resolves to its own pack, flagged for read-back."""
    r64 = resolve_sku(repo, "Saffola Gold", retailer_id="R064")
    r22 = resolve_sku(repo, "Saffola Gold", retailer_id="R022")
    assert (r64.sku, r64.needs_readback) == ("P006", True)
    assert (r22.sku, r22.needs_readback) == ("P007", True)


def test_context_reference_resolves_offered_alternative(repo: SQLiteRepository) -> None:
    """After the agent offers Parachute 200 ml for an out-of-stock 500 ml, "haan 200 ml wala" is P002."""
    r = resolve_sku(repo, "haan, 200 ml wala de do", retailer_id="R059", context_sku="P002")
    assert (r.status, r.sku) == ("RESOLVED", "P002")


def test_E16_unknown_product_not_found(repo: SQLiteRepository) -> None:
    """A product outside the catalogue is not matched to anything. REQ: E16."""
    assert resolve_sku(repo, "mustard oil ek litre").status == "NOT_FOUND"
    assert resolve_sku(repo, "Dabur Amla").status == "NOT_FOUND"
