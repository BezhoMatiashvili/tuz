"""Pack pricing for the assistant's catalogue, whose oil prices and counts are per litre."""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any

from automotive import stock
from automotive.categories import OIL_EXCLUSIONS, PATTERNS
from automotive.oil_match import PACK, normalize_grade, pack_litres

_FLUID = re.compile(
    r"^(?:ზეთი|(?:ძრავის|ტრანსმისიის|კოლოფის|ჰიდრავლიკის|რედუქტორის|კომპრესორის|ხიდის)"
    r"\s+ზეთი?|(?:სინთეტური|სინთეთური|მექანიკური)\s+"
    r"(?:ძრავის|კოლოფის|ჰიდრავლიკის)\s+ზეთი|engine oil|motor oil|gear oil|"
    r"transmission (?:oil|fluid))(?=\W|$)", re.IGNORECASE,
)
_VOLUME = re.compile(
    r"(?<![\w.,/\-])(\d{1,3}(?:[.,]\d{1,3})?)\s*"
    r"(?:lit(?:res?|ers?)|ltr|lt|l|ლიტრ[ა-ჰ]*|ლ|литр[а-яё]*|л)(?!\w)", re.IGNORECASE,
)
# Sizes the shop writes in ways the pack reading does not know: "4 LIT", Valvoline's box
# "4/4 SW", and a drum named by its bare size at the end.
_SIZE = re.compile(
    r"(?<![\w.,])(\d{1,3})\s*lit(?![a-z])|\d+/(\d{1,2})\s+n?sw\b|(?<![\w.,/\-])(20\d)\s*$",
    re.IGNORECASE,
)
# The article number some names open with ("831705/MOBIL-1 ...").
_ARTICLE = re.compile(r"^[\w.\-]*\d[\w.\-]*\s*/\s*")


def is_oil(name: str) -> bool:
    return bool(_FLUID.match(name.strip()))


def is_engine_oil(name: str) -> bool:
    return (is_oil(name) and bool(re.search(PATTERNS["engine_oil"], name, re.IGNORECASE))
            and not re.search(OIL_EXCLUSIONS, name, re.IGNORECASE))


def is_oil_filter(name: str) -> bool:
    # The catalogue writes it both ways round: "ზეთის ფილტრი" and "ფილტრი ზეთის MANN".
    return bool(re.search(PATTERNS["oil_filter"] + r"|ფილტრი\s+ზეთი?ს(\W|$)", name, re.IGNORECASE))


def oil_pack(name: str) -> float | None:
    """The litres of one pack of an oil row: what its name states, and one litre when it
    states no size (the owner's rule). None for a name stating two sizes, or no oil."""
    if not is_oil(name):
        return None
    if PACK.search(name):
        return pack_litres(name)
    written = _SIZE.search(name.strip())
    return float(next(filter(None, written.groups()))) if written else 1.0


def oil_title(name: str) -> str:
    """An oil's name without its "ზეთი" opening, article number and pack size: the same for
    every pack of one oil."""
    title = _ARTICLE.sub("", _FLUID.sub("", name.strip()).strip())
    return " ".join(_VOLUME.sub(" ", title).split())


def oil_grade_conflict(name: str, code: str) -> bool:
    if not is_oil(name):
        return False
    named, coded = normalize_grade(name), normalize_grade(code)
    return bool(named and coded and named != coded)


def pack_price(price_per_litre: Any, litres: float) -> float | None:
    if (isinstance(price_per_litre, bool) or not isinstance(price_per_litre, int | float)
            or not 0 < price_per_litre < float("inf")):
        return None
    return _money(Decimal(str(price_per_litre)) * Decimal(str(litres)))


def _money(value: Decimal) -> float | None:
    with localcontext() as context:
        context.prec = max(context.prec, value.adjusted() + 4)
        rounded = float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    return rounded if 0 < rounded < float("inf") else None


def pack_counts(counts: Any, litres: float) -> dict[str, int | None]:
    counts = counts if isinstance(counts, dict) else {}
    size = Decimal(str(litres))
    result: dict[str, int | None] = {}
    for key in ("store", "tuz11"):
        amount = stock.parse_count(counts.get(key))
        result[key] = (int(Decimal(str(amount)) // size)
                       if amount is not None and 0 <= amount < float("inf") else None)
    return result


def requested_litres(text: str) -> set[float]:
    """Read explicit volume units so bare numbers and SAE grades cannot become quantities."""
    return {float(match.replace(",", ".")) for match in _VOLUME.findall(text)}


def fill(packs: list[tuple[float, float, int]],
         litres: float) -> tuple[float, float, list[tuple[float, float, int]]] | None:
    """The cheapest way to buy exactly ``litres`` from ``packs`` of (litres, price, in stock), or
    else the smallest amount above: (litres bought, total, [(litres, price, number)]), the
    larger packs first. None when the stock does not reach the litres."""
    wanted = Decimal(str(litres))
    best: dict[Decimal, tuple[Decimal, int, list]] = {Decimal(0): (Decimal(0), 0, [])}
    for size, price, stocked in sorted(packs, reverse=True):
        step, cost = Decimal(str(size)), Decimal(str(price))
        for volume, (total, bought, picked) in list(best.items()):
            for number in range(1, stocked + 1):
                if volume + step * (number - 1) >= wanted:
                    break
                reached = volume + step * number
                found = (total + cost * number, bought + number, [*picked, (size, price, number)])
                if reached not in best or found[:2] < best[reached][:2]:
                    best[reached] = found
    covering = [volume for volume in best if volume >= wanted]
    if not covering:
        return None
    volume = min(covering)
    total, _, picked = best[volume]
    rounded = _money(total)
    return (float(volume), rounded, picked) if rounded is not None else None
