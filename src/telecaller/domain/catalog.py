"""SKU resolver: from the retailer's own words to exactly one SKU, or to an explicit ambiguity set.

The resolver runs in code on the RAW utterance (decision D10); the LLM's product words are never trusted,
because in our spike models expanded product names and assumed pack sizes. Rules (decision D21):

* brands are matched by alias, by script (पैराशूट, சஃபோலா ...) and by fuzzy match, plus an explicit list of
  near-misses heard from STT ("Safola", "Saffona", "Libon", "निहाल", "Arashoot");
* "advanced" is normalised to the catalogue's spelling "Advansed";
* the pack size is never inferred from SKU-ID order or price; a family with several packs is clarified
  unless the words or the agent's immediately preceding mention (``context_sku``) resolve it;
* "Saffola Gold" with no pack resolves only for retailers who buy just one Gold pack (24 buy only the 5 L,
  so the README's "1-litre packs" default would be wrong for them); the result is flagged for read-back;
* a volume that is not a pack ("Saffola Gold 10 litre") returns ``MEASURE`` so the agent asks 10 x 1 L or
  2 x 5 L (E14).

Decision: rules plus a small lexicon over a learned entity linker, because the catalogue has 20 SKUs and
every ambiguity must be explainable and tested; the lexicon grows from resolved escalations.
REQ: FC-03, CS12, E14, E16, E18, I3.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction

from rapidfuzz import fuzz

from telecaller.data.repository import SQLiteRepository
from telecaller.domain.quantity import normalise, parse_quantity, tokens
from telecaller.domain.recommender import pack_volume

#: Brand aliases (normalised, lower case) -> catalogue brand. Includes native scripts and STT near-misses.
BRAND_ALIASES: dict[str, str] = {
    "parachute": "Parachute", "parashoot": "Parachute", "parashute": "Parachute", "arashoot": "Parachute",
    "पैराशूट": "Parachute", "पैराशुट": "Parachute", "பாராசூட்": "Parachute", "పారాచూట్": "Parachute",
    "ಪ್ಯಾರಾಚೂಟ್": "Parachute", "പാരച്യൂട്ട്": "Parachute", "প্যারাসুট": "Parachute", "પેરાશૂટ": "Parachute",
    "saffola": "Saffola", "safola": "Saffola", "saffona": "Saffola", "safffola": "Saffola", "सफोला": "Saffola",
    "सफ़ोला": "Saffola", "சஃபோலா": "Saffola", "சபோலா": "Saffola", "సఫోలా": "Saffola", "ಸಫೋಲಾ": "Saffola",
    "livon": "Livon", "libon": "Livon", "lewon": "Livon", "levon": "Livon", "लिवॉन": "Livon", "लिवोन": "Livon",
    "லிவான்": "Livon", "లివాన్": "Livon",
    "setwet": "Set Wet", "सेटवेट": "Set Wet",
    "nihar": "Nihar", "nihaar": "Nihar", "निहार": "Nihar", "निहाल": "Nihar", "நிஹார்": "Nihar", "నిహార్": "Nihar",
}
#: Two-word brand forms (matched on adjacent tokens).
BRAND_BIGRAMS: dict[tuple[str, str], str] = {("set", "wet"): "Set Wet", ("set", "weight"): "Set Wet",
                                             ("सेट", "वेट"): "Set Wet", ("ஸெட்", "வெட்"): "Set Wet"}

#: Product-line keywords -> SKUs they narrow to (lower case; native-script words included).
LINE_KEYWORDS: dict[str, set[str]] = {
    "coconut": {"P001", "P002", "P003", "P017", "P018"}, "nariyal": {"P001", "P002", "P003", "P017", "P018"},
    "नारियल": {"P001", "P002", "P003", "P017", "P018"}, "naturals": {"P017", "P018"},
    "advansed": {"P004", "P005"}, "advanced": {"P004", "P005"}, "jasmine": {"P004"}, "chameli": {"P004"},
    "चमेली": {"P004"}, "aloe": {"P005"}, "aloevera": {"P005"}, "एलोवेरा": {"P005"},
    "gold": {"P006", "P007"}, "गोल्ड": {"P006", "P007"}, "active": {"P008"}, "एक्टिव": {"P008"},
    "oats": {"P009", "P010"}, "oat": {"P009", "P010"}, "ओट्स": {"P009", "P010"}, "masala": {"P011"},
    "मसाला": {"P011"}, "serum": {"P012", "P013"}, "सीरम": {"P012", "P013"},
    "gel": {"P014"}, "जेल": {"P014"}, "deo": {"P015"}, "deodorant": {"P015"}, "spray": {"P015"},
    "cream": {"P016"}, "क्रीम": {"P016"}, "honey": {"P019"}, "shahad": {"P019"}, "शहद": {"P019"},
    "peanut": {"P020"}, "butter": {"P020"},
}
#: "masala oats" must not also match plain oats: masala wins when both are said.
SMALL_WORDS = {"small", "chhota", "chhoti", "chota", "choti", "छोटा", "छोटी", "chinna", "சின்ன"}
BIG_WORDS = {"big", "bada", "badi", "large", "बड़ा", "बड़ी", "periya", "பெரிய"}
REFERENCE_WORDS = {"wahi", "wohi", "same", "that", "wala", "waala", "वही", "वाला", "usi", "yahi", "it"}
BOTTLE_WORDS = {"bottle", "bottles", "botal", "बोतल", "பாட்டில்"}
#: Words that carry no product meaning; a bare pack size counts as a product reference only among these.
FILLER_WORDS = REFERENCE_WORDS | {"haan", "ha", "ji", "ke", "ka", "ki", "de", "do", "dena", "dijiye", "bhej", "bhejo",
                                  "bhejna", "chahiye", "please", "aur", "the", "a", "of", "send", "need", "want",
                                  "give", "me", "wali", "waali", "वाली", "के", "का", "की", "दे", "दो", "भेज", "चाहिए",
                                  "हाँ", "हां", "जी", "pieces", "piece", "packet", "packets", "pack", "ml", "litre",
                                  "liter", "l", "g", "kg", "gram", "ek", "one"}


def _is_filler(tok: str) -> bool:
    """True when a token carries no product meaning (a filler, a number or a unit).

    Args:
        tok: A normalised token.

    Returns:
        Whether the token can be ignored when matching a bare pack size.
    """
    from telecaller.domain.quantity import MEASURE_UNITS, NUMBER_WORDS
    return tok in FILLER_WORDS or tok in NUMBER_WORDS or tok in MEASURE_UNITS or tok.replace(".", "").isdigit()


@dataclass(frozen=True)
class Resolution:
    """Outcome of resolving one utterance to a SKU.

    Attributes:
        status: ``RESOLVED``, ``AMBIGUOUS``, ``MEASURE`` or ``NOT_FOUND``.
        sku: The SKU when resolved.
        candidates: Ordered SKUs to offer in a clarification question (bought-before first).
        score: Match confidence 0-100 (100 = exact alias); below the configured threshold is a weak match.
        brand: Brand heard, if any.
        volume: Total volume or mass heard for ``MEASURE`` (e.g. 10 litres).
        needs_readback: True when a default was applied (Saffola Gold by history) and must be read back.
        notes: Explanations for logs and the console.
    """

    status: str
    sku: str | None = None
    candidates: tuple[str, ...] = ()
    score: int = 0
    brand: str | None = None
    volume: Fraction | None = None
    needs_readback: bool = False
    notes: tuple[str, ...] = field(default_factory=tuple)


def _brands(toks: list[str]) -> tuple[set[str], int]:
    """Find brands by alias, bigram and fuzzy match.

    Args:
        toks: Normalised tokens.

    Returns:
        (brands found, best score).
    """
    found, best = set(), 0
    for a, b in zip(toks, toks[1:], strict=False):
        if (a, b) in BRAND_BIGRAMS:
            found.add(BRAND_BIGRAMS[(a, b)])
            best = 100
    for t in toks:
        if t in BRAND_ALIASES:
            found.add(BRAND_ALIASES[t])
            best = 100
        elif len(t) >= 5 and t.isascii():
            # Decision: fuzzy only for Latin tokens of 5+ letters, threshold 85, so short words such as
            # "aur" or city names never become brands; known STT near-misses are explicit aliases above.
            for alias, brand in BRAND_ALIASES.items():
                if alias.isascii():
                    s = fuzz.ratio(t, alias)
                    if s >= 85:
                        found.add(brand)
                        best = max(best, int(s))
    return found, best


def _kind(unit: str) -> str:
    """Measure kind: ``"liquid"`` for ml/litre, ``"mass"`` for g/kg.

    Decision: compare (amount, kind), never amount alone, so "500 ml" can never match a 500 g pack of oats.

    Args:
        unit: Unit text such as "ml", "litre", "g", "kg".

    Returns:
        The kind.
    """
    return "liquid" if unit.lower() in ("ml", "litre", "l") else "mass"


def _pack(pack_size: str) -> tuple[Fraction, str]:
    """A catalogue pack size as (amount in litres or kilograms, kind).

    Args:
        pack_size: Pack_Size text.

    Returns:
        (amount, kind).
    """
    return pack_volume(pack_size), _kind(pack_size.split()[1])


def _measure_volumes(text: str) -> list[tuple[Fraction, str]]:
    """Every pack size or volume heard, as (amount in litres or kilograms, kind).

    Args:
        text: Utterance.

    Returns:
        Measures, e.g. [(1/2, "liquid")] for "500 ml".
    """
    return [(qty / 1000 if unit in ("ml", "g") else qty, _kind(unit)) for qty, unit in parse_quantity(text).measures]


def resolve_sku(repo: SQLiteRepository, utterance: str, retailer_id: str | None = None,
                context_sku: str | None = None) -> Resolution:
    """Resolve the product a retailer means.

    Args:
        repo: Repository (catalogue and history).
        utterance: The retailer's raw words.
        retailer_id: Used to order candidates (bought-before first) and for the Saffola Gold rule.
        context_sku: The SKU the agent mentioned immediately before (resolves "haan, 200 ml wala").

    Returns:
        A ``Resolution``.
    """
    text = normalise(utterance)
    toks = tokens(text)
    products = {p.sku_id: p for p in repo.products()}
    brands, score = _brands(toks)
    line: set[str] | None = None
    for t in toks:
        if t in LINE_KEYWORDS:
            line = LINE_KEYWORDS[t] if line is None else (line & LINE_KEYWORDS[t]) or line
    if "masala" in toks or "मसाला" in toks:
        line = {"P011"}
    if "advansed" not in toks and "advanced" not in toks and line and line <= {"P001", "P002", "P003", "P017", "P018"}:
        pass  # plain coconut oil requested explicitly
    cands = set(products)
    notes: list[str] = []
    if brands:
        cands = {k for k in cands if products[k].brand in brands}
    if line is not None:
        cands &= line
    if not brands and line is None:
        if context_sku:
            ctx = products[context_sku]
            cands = {k for k, p in products.items() if p.product_name == ctx.product_name}
            notes.append(f"resolved against the agent's previous mention ({ctx.display_name})")
            score = 90
        elif not _measure_volumes(text) or [t for t in toks if not _is_filler(t)]:
            # Unknown product words ("mustard oil ek litre") are not a catalogue item (E16).
            return Resolution("NOT_FOUND", score=0, notes=("no brand or product words",))
        else:
            score = 70
    volumes = _measure_volumes(text)
    if volumes:
        by_pack = {k for k in cands if _pack(products[k].pack_size) in volumes}
        if by_pack:
            cands = by_pack
        else:
            vol, kind = max(volumes)
            fits = {k for k in cands if _pack(products[k].pack_size)[1] == kind
                    and vol % _pack(products[k].pack_size)[0] == 0}
            if fits:
                return Resolution("MEASURE", candidates=_order(repo, retailer_id, fits), score=score,
                                  brand=_one(brands), volume=vol,
                                  notes=(f"{vol} is a volume, not a pack: ask which packs (E14)",))
    if set(toks) & BOTTLE_WORDS:
        cands = {k for k in cands if _pack(products[k].pack_size)[1] == "liquid"} or cands
    kinds = {_pack(products[k].pack_size)[1] for k in cands}
    if set(toks) & SMALL_WORDS and len(cands) > 1 and len(kinds) == 1:
        smallest = min(_pack(products[k].pack_size)[0] for k in cands)
        cands = {k for k in cands if _pack(products[k].pack_size)[0] == smallest}
    if set(toks) & BIG_WORDS and len(cands) > 1 and len(kinds) == 1:
        largest = max(_pack(products[k].pack_size)[0] for k in cands)
        cands = {k for k in cands if _pack(products[k].pack_size)[0] == largest}
    if context_sku and len(cands) > 1 and context_sku in cands and set(toks) & REFERENCE_WORDS:
        cands = {context_sku}
        notes.append("reference word resolved to the agent's previous mention")
    if cands == {"P006", "P007"} and retailer_id:
        gold = {h.sku_id for h in repo.history(retailer_id)} & {"P006", "P007"}
        if len(gold) == 1:
            sku = gold.pop()
            return Resolution("RESOLVED", sku=sku, candidates=(sku,), score=score, brand="Saffola",
                              needs_readback=True, notes=("Saffola Gold pack taken from the retailer's history",))
    if not cands:
        return Resolution("NOT_FOUND", score=score, brand=_one(brands), notes=("no catalogue match",))
    ordered = _order(repo, retailer_id, cands)
    if len(ordered) == 1:
        return Resolution("RESOLVED", sku=ordered[0], candidates=ordered, score=score, brand=_one(brands),
                          notes=tuple(notes))
    return Resolution("AMBIGUOUS", candidates=ordered, score=score, brand=_one(brands), notes=tuple(notes))


def _order(repo: SQLiteRepository, retailer_id: str | None, skus: set[str]) -> tuple[str, ...]:
    """Order candidates for a clarification question: bought before first, then SKU ID.

    Args:
        repo: Repository.
        retailer_id: Retailer (optional).
        skus: Candidate SKUs.

    Returns:
        Ordered SKU IDs.
    """
    bought = {h.sku_id for h in repo.history(retailer_id)} if retailer_id else set()
    return tuple(sorted(skus, key=lambda k: (k not in bought, k)))


def _one(brands: set[str]) -> str | None:
    """The single brand heard, or None when zero or several.

    Args:
        brands: Brands found.

    Returns:
        A brand name or None.
    """
    return next(iter(brands)) if len(brands) == 1 else None


def clarification_options(repo: SQLiteRepository, res: Resolution, limit: int = 3) -> list[str]:
    """Full spoken names for a clarification question (at most ``limit``; E49: never read long lists).

    Args:
        repo: Repository.
        res: An ambiguous resolution.
        limit: Maximum options.

    Returns:
        Display names such as "Parachute Coconut Oil 200 ml".
    """
    return [repo.product(k).display_name for k in res.candidates[:limit]]
