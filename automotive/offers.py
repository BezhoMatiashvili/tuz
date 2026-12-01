"""Discounts, bundles and what customers are told about a service.

One module for the rules, so the dashboard, the website and the assistant cannot disagree about
a price, whether a bundle can be sold, or the words that offer it. Money is computed in
Decimal and rounded once, to cents, half up; floats appear only at the JSON edge.

Inventory rows come from the in-memory catalogue (automotive.site_catalog). Their price is
per piece, except engine and other oils, whose price and stock are per litre: an oil is sold
and discounted by the pack its name states.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from threading import Lock
from typing import Any

from automotive.assistant_oil_quote import fill, is_oil, oil_pack, oil_title, pack_counts
from automotive.messenger_render import price_text
from automotive.stock import IN_STORE, WITHIN_HOURS

LOGGER = logging.getLogger(__name__)
TBILISI = timezone(timedelta(hours=4))  # Georgia keeps UTC+4 all year.
SELLABLE = (IN_STORE, WITHIN_HOURS)
CENT = Decimal("0.01")
UNIT = Decimal("0.000001")  # a litre price made from a pack price; the pack rounds back to it
MAX_ITEMS = 100  # rows of one discount, and of all lines of one bundle together
MAX_LINES = 8
MAX_LINE_ITEMS = 40
MAX_LITRES = 20
NAME_LENGTH = 120  # of a row's name as stored, to be shown once the row has left the list
TITLE_LENGTH = 60
LABEL_LENGTH = 40
CARS_LENGTH = 120
ENDING_DAYS = 7
# The assistant refuses a reply that states an amount of money, so a name holding one would
# make it refuse every reply that offers it. The same pattern as automotive.assistant.PRICE.
AMOUNT = re.compile(
    r"\d[\d.,]*\s?(?:₾|\$|€|(?:gel|lari|usd|eur)\b|ლარ(?:ი|ის|ად|ით|ში|ზე)?(?![ა-ჰ])"
    r"|лар(?:и|ей|я|ов)?(?![а-яё])|руб(?:лей|ля|ль|\.)?(?![а-яё])|доллар|евро)"
    r"|(?:₾|\$|€|\bgel\b)\s?\d", re.IGNORECASE)
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
WORDS = {
    "ka": {"separately": "ცალ-ცალკე {sum}, ზოგავთ {saves}", "by_car": "თქვენი მანქანისთვის",
           "litres": "{litres} ლ"},
    "en": {"separately": "Separately {sum}, you save {saves}", "by_car": "to fit your car",
           "litres": "{litres} L"},
    "ru": {"separately": "По отдельности {sum}, экономия {saves}",
           "by_car": "под ваш автомобиль", "litres": "{litres} л"},
}


# -- money ---------------------------------------------------------------------------------


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def amount(value: Any) -> Decimal | None:
    """A positive, finite number as a Decimal, or None."""
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() and result > 0 else None


def pack_size(name: str) -> float | None:
    """The litres of one pack of an oil row; 1 for anything that is not an oil; None for an
    oil whose name states two sizes."""
    return oil_pack(name) if is_oil(name) else 1.0


def stocked(item: Any) -> int:
    """How many pieces (packs, for an oil) of a row the shop can sell now."""
    if item.state not in SELLABLE:
        return 0
    if is_oil(item.name):
        counts = pack_counts({"store": item.store, "tuz11": item.tuz11},
                             pack_size(item.name) or 1)
        return sum(value or 0 for value in counts.values())
    return max(1, int((item.store or 0) + (item.tuz11 or 0)))


def _piece(unit: Any, size: float) -> Decimal | None:
    """What a customer pays for one piece or pack at this price per catalogue unit."""
    price = amount(unit)
    return None if price is None else money(price * Decimal(str(size)))


# -- discounts -----------------------------------------------------------------------------


def window(row: dict, now: datetime) -> str:
    """Where ``now`` falls in a row's dates: scheduled, on or ended."""
    starts, ends = row.get("starts_at"), row.get("ends_at")
    if starts is not None and now < starts:
        return "scheduled"
    return "ended" if ends is not None and now >= ends else "on"


@dataclass(frozen=True, slots=True)
class Deal:
    price: float  # per catalogue unit (a litre for an oil)
    was: float  # the list price per catalogue unit
    percent: int  # whole percent off, for a label
    discount_id: int


class PriceBook:
    """The one effective-price rule. Of the discounts running on a row the lowest price wins,
    and a discount that would not lower what the customer pays is ignored."""

    def __init__(self, discounts: Iterable[dict] = (), now: datetime | None = None) -> None:
        moment = now or datetime.now(UTC)
        self._rules: dict[str, list[tuple[int, str, Decimal]]] = {}
        for row in discounts:
            if not row.get("is_published") or window(row, moment) != "on":
                continue
            for item in row.get("items") or []:
                value = amount(row.get("percent") if row.get("kind") == "percent"
                               else item.get("price"))
                if value is not None:
                    self._rules.setdefault(str(item.get("id")), []).append(
                        (row["discount_id"], str(row.get("kind")), value))

    def __bool__(self) -> bool:
        return bool(self._rules)

    def deal(self, sid: str, name: str, list_price: Any) -> Deal | None:
        rules = self._rules.get(str(sid))
        listed = amount(list_price)
        if not rules or listed is None:
            return None
        size = pack_size(name)
        best: tuple[Decimal, int] | None = None
        for discount_id, kind, value in rules:
            if kind == "percent":
                unit = listed * (100 - value) / 100
            elif size is None:  # A pack price for an oil whose pack cannot be read.
                continue
            else:
                unit = value / Decimal(str(size))
            sized = Decimal(str(size or 1))
            unit = money(unit) if sized == 1 else unit.quantize(UNIT, rounding=ROUND_HALF_UP)
            if not 0 < money(unit * sized) < money(listed * sized):
                continue
            if best is None or unit < best[0]:
                best = (unit, discount_id)
        if best is None:
            return None
        off = int(((1 - best[0] / listed) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        return Deal(float(best[0]), float(listed), off, best[1])

    def price(self, item: Any) -> float | None:
        """A row's price per catalogue unit as customers pay it today."""
        deal = self.deal(item.sid, item.name, item.price)
        return deal.price if deal else item.price


# -- inventory rows as the dashboard shows them ---------------------------------------------


def item_view(item: Any, book: PriceBook) -> dict:
    size = pack_size(item.name)
    sized = size or 1.0
    price = _piece(item.price, sized)
    deal = book.deal(item.sid, item.name, item.price)
    now = _piece(deal.price, sized) if deal else None
    return {"id": item.sid, "name": item.name, "brand": item.brand, "fits": item.model,
            "code": item.code, "oil": is_oil(item.name),
            "litres": size if is_oil(item.name) else None,
            "price": float(price) if price is not None else None,
            "deal_price": float(now) if now is not None else None,
            "percent": deal.percent if deal else None, "state": item.state,
            "stock": stocked(item), "missing": False}


def _missing(stored: dict) -> dict:
    return {"id": str(stored.get("id")), "name": str(stored.get("name") or ""), "brand": "",
            "fits": "", "code": "", "oil": False, "litres": None, "price": None,
            "deal_price": None, "percent": None, "state": "MISSING", "stock": 0,
            "missing": True}


def _items(stored: list[dict], catalog: Any, book: PriceBook) -> list[dict]:
    return [item_view(row, book) if (row := catalog.by_id.get(str(entry.get("id"))))
            else _missing(entry) for entry in stored]


# -- bundles -------------------------------------------------------------------------------


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def _line(line: dict, catalog: Any, services: dict[int, dict], book: PriceBook) -> dict:
    """One line of a bundle: its names, whether it can be served now, and the least a customer
    would pay for it on its own (``amount``, None when a price is unknown)."""
    kind = line.get("kind")
    view: dict[str, Any] = {"kind": kind, "reason": None, "amount": None, "choices": [],
                            "in_stock": 0}
    if kind == "service":
        service = services.get(line.get("service_id"))
        view["service_id"] = line.get("service_id")
        view["label_ka"] = service["title_ka"] if service else ""
        view["label_en"] = service["title_en"] if service else ""
        if service is None:
            view["reason"] = "SERVICE_MISSING"
            return view
        view["duration_minutes"] = service.get("duration_minutes")
        price = service.get("price_from")
        if price is not None:
            view["amount"] = float(money(Decimal(str(price))))
        if not service.get("is_published", True):
            view["reason"] = "SERVICE_HIDDEN"
        elif service.get("is_paused"):
            view["reason"] = "SERVICE_PAUSED"
        return view

    stored = line.get("items") or []
    rows = [row for entry in stored if (row := catalog.by_id.get(str(entry.get("id"))))]
    view["choices"] = _items(stored, catalog, book)
    available = [row for row in rows if stocked(row)]
    view["in_stock"] = len(available)
    if kind == "oil":
        litres = float(line.get("litres") or 0)
        title = oil_title(rows[0].name if rows else str((stored or [{}])[0].get("name") or ""))
        view.update(litres=litres, label_ka=title, label_en=title)
        if not rows:
            view["reason"] = "MISSING_ITEM"
            return view
        packs = []
        for row in available:
            size = pack_size(row.name)
            price = _piece(book.price(row), size) if size else None
            if price is not None:
                packs.append((size, float(price), stocked(row)))
        picked = fill(packs, litres) if litres > 0 else None
        if picked is None:
            view["reason"] = "OUT_OF_STOCK"
        else:
            view["amount"] = picked[1]
            view["packs"] = [{"litres": size, "price": price, "count": count}
                             for size, price, count in picked[2]]
        return view

    view.update(label_ka=str(line.get("label_ka") or ""),
                label_en=str(line.get("label_en") or ""))
    if not rows:
        view["reason"] = "MISSING_ITEM"
        return view
    if not available:
        view["reason"] = "OUT_OF_STOCK"
    prices = [price for row in (available or rows)
              if (price := _piece(book.price(row), pack_size(row.name) or 1)) is not None]
    if prices:
        view["amount"] = float(min(prices))
    return view


def _dates(row: dict) -> dict:
    """The first and last day a row runs, as Tbilisi dates; '' for an open end."""
    starts, ends = row.get("starts_at"), row.get("ends_at")
    return {"starts_on": starts.astimezone(TBILISI).date().isoformat() if starts else "",
            "ends_on": (ends - timedelta(seconds=1)).astimezone(TBILISI).date().isoformat()
            if ends else ""}


def _ends_soon(row: dict, now: datetime) -> bool:
    ends = row.get("ends_at")
    return ends is not None and now < ends <= now + timedelta(days=ENDING_DAYS)


def bundle_view(row: dict, catalog: Any, services: dict[int, dict], book: PriceBook,
                now: datetime | None = None) -> dict:
    moment = now or datetime.now(UTC)
    lines = [_line(line, catalog, services, book) for line in row.get("lines") or []]
    reasons = [{"code": line["reason"], "line": index}
               for index, line in enumerate(lines) if line["reason"]]
    price = money(Decimal(str(row.get("price") or 0)))
    separately = None
    if lines and all(line["amount"] is not None for line in lines):
        separately = money(sum((Decimal(str(line["amount"])) for line in lines), Decimal(0)))
    saves = separately - price if separately is not None and separately > price else None
    when = window(row, moment)
    if not row.get("is_published"):
        state = "draft"
    elif when != "on":
        state = when
    else:
        state = "hidden" if reasons else "selling"
    return {"id": row.get("bundle_id"), "title_ka": row.get("title_ka") or "",
            "title_en": row.get("title_en") or "", "cars": row.get("cars") or "",
            "price": float(price), "state": state, "reasons": reasons, "lines": lines,
            "separately": float(separately) if separately is not None else None,
            "saves": float(saves) if saves is not None else None,
            "published": bool(row.get("is_published")), "version": row.get("version"),
            "ends_soon": state == "selling" and _ends_soon(row, moment), **_dates(row)}


def discount_view(row: dict, catalog: Any, book: PriceBook,
                  now: datetime | None = None) -> dict:
    """A campaign with each row's list price, the price it gives and what it saves. ``book``
    holds every running discount, to say where another one is lower."""
    moment = now or datetime.now(UTC)
    # This campaign alone, whatever its dates or switch say: what it would do.
    alone = PriceBook([{**row, "is_published": True, "starts_at": None, "ends_at": None}],
                      moment)
    items = []
    for entry in row.get("items") or []:
        found = catalog.by_id.get(str(entry.get("id")))
        if found is None:
            items.append({**_missing(entry), "now": None, "saves": None,
                          "warning": "MISSING_ITEM", "new_price": entry.get("price")})
            continue
        view = item_view(found, PriceBook())
        deal = alone.deal(found.sid, found.name, found.price)
        size = pack_size(found.name) or 1
        new = _piece(deal.price, size) if deal else None
        best = book.deal(found.sid, found.name, found.price)
        warning = None
        if deal is None:
            warning = "NOT_LOWER" if view["price"] is not None else "NO_PRICE"
        elif best and best.discount_id != row.get("discount_id") and best.price < deal.price:
            warning = "OTHER_IS_LOWER"
        elif not view["stock"]:
            warning = "OUT_OF_STOCK"
        items.append({**view, "now": float(new) if new is not None else None,
                      "saves": float(Decimal(str(view["price"])) - new)
                      if new is not None else None,
                      "warning": warning, "new_price": entry.get("price")})
    when = window(row, moment)
    state = "draft" if not row.get("is_published") else "running" if when == "on" else when
    percent = row.get("percent")
    return {"id": row.get("discount_id"), "title_ka": row.get("title_ka") or "",
            "title_en": row.get("title_en") or "", "kind": row.get("kind"),
            "percent": float(percent) if percent is not None else None, "items": items,
            "state": state, "published": bool(row.get("is_published")),
            "version": row.get("version"),
            "ends_soon": state == "running" and _ends_soon(row, moment), **_dates(row)}


def overview(data: dict, catalog: Any, now: datetime | None = None) -> dict:
    """Everything the dashboard's Offers pages show, from the stored rows."""
    moment = now or datetime.now(UTC)
    book = PriceBook(data.get("discounts") or [], moment)
    services = {row["service_id"]: row for row in data.get("services") or []}
    bundles = [bundle_view(row, catalog, services, book, moment)
               for row in data.get("bundles") or []]
    discounts = [discount_view(row, catalog, book, moment)
                 for row in data.get("discounts") or []]
    discounted = sum(1 for item in catalog.items
                     if book.deal(item.sid, item.name, item.price))
    used: dict[int, int] = {}
    for row in data.get("bundles") or []:
        for service_id in {line.get("service_id") for line in row.get("lines") or []
                           if line.get("kind") == "service"}:
            used[service_id] = used.get(service_id, 0) + 1
    return {"bundles": bundles, "discounts": discounts,
            "services": [{**row, "used_in": used.get(row["service_id"], 0)}
                         for row in data.get("services") or []],
            "summary": {"selling": sum(b["state"] == "selling" for b in bundles),
                        "hidden": sum(b["state"] == "hidden" for b in bundles),
                        "discounted": discounted,
                        "ending": sum(o["ends_soon"] for o in [*bundles, *discounts])}}


def bundle_message(view: dict, language: str) -> str:
    """The words that offer a bundle in a chat, written by the code, never by the model.
    Russian takes the English names: bundles and services are named in two languages."""
    words = WORDS.get(language, WORDS["ka"])
    names = "ka" if language == "ka" else "en"
    form = "en" if language == "en" else "ka"  # how the amount is written
    lines = [f"{view[f'title_{names}']}: {price_text(view['price'], form)}"]
    for line in view["lines"]:
        label = line[f"label_{names}"]
        if line["kind"] == "oil":
            label = f"{label} {words['litres'].format(litres=_number(line['litres']))}"
        elif line["kind"] == "part" and len(line["choices"]) > 1:
            label = f"{label} ({words['by_car']})"
        lines.append(f"• {label}")
    if view.get("saves"):
        lines.append(words["separately"].format(sum=price_text(view["separately"], form),
                                                saves=price_text(view["saves"], form)))
    return "\n".join(lines)


# -- validation ----------------------------------------------------------------------------


def _title(payload: dict, name: str, errors: dict, maximum: int = TITLE_LENGTH,
           required: bool = True, path: str = "") -> str:
    path = path or name
    value = payload.get(name)
    value = "" if value is None else value
    if not isinstance(value, str):
        errors[path] = "INVALID"
        return ""
    text = " ".join(CONTROL.sub(" ", value).split())
    if len(text) > maximum:
        errors[path] = "TOO_LONG"
    elif required and not text:
        errors[path] = "REQUIRED"
    elif AMOUNT.search(text):
        errors[path] = "HAS_AMOUNT"
    return text


def _price(value: Any, errors: dict, path: str) -> float | None:
    if value in (None, ""):
        errors[path] = "REQUIRED"
        return None
    price = amount(value)
    if price is None or price >= 10_000_000 or money(price) <= 0:
        errors[path] = "INVALID"
        return None
    return float(money(price))


def _period(payload: dict, errors: dict) -> tuple[datetime | None, datetime | None]:
    """starts_on and ends_on, both whole Tbilisi days, as the half-open span they cover."""
    days: dict[str, date | None] = {}
    for name in ("starts_on", "ends_on"):
        value = payload.get(name) or ""
        try:
            days[name] = date.fromisoformat(value) if value else None
        except (TypeError, ValueError):
            errors[name], days[name] = "INVALID", None
        if days[name] and not 2000 <= days[name].year <= 2100:
            errors[name], days[name] = "INVALID", None
    first, last = days["starts_on"], days["ends_on"]
    if first and last and last < first:
        errors["ends_on"] = "BEFORE_START"
        last = None
    start = datetime(first.year, first.month, first.day, tzinfo=TBILISI) if first else None
    end = (datetime(last.year, last.month, last.day, tzinfo=TBILISI) + timedelta(days=1)
           if last else None)
    return start, end


def _published(payload: dict, errors: dict) -> bool:
    value = payload.get("is_published", False)
    if not isinstance(value, bool):
        errors["is_published"] = "INVALID"
    return value is True


def _rows(value: Any, catalog: Any, errors: dict, path: str, maximum: int) -> list[tuple]:
    """(entry as sent, stored {id, name}, catalogue row or None) for each chosen item. A row
    that has left the stock list is kept under the name it was stored with."""
    if not isinstance(value, list) or not value:
        errors[path] = "REQUIRED" if value in (None, []) else "INVALID"
        return []
    if len(value) > maximum:
        errors[path] = "TOO_MANY"
        return []
    found, seen = [], set()
    for index, entry in enumerate(value):
        sid = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(sid, str) or not 0 < len(sid) <= 80 or CONTROL.search(sid):
            errors[f"{path}.{index}"] = "INVALID"
            continue
        if sid in seen:
            continue
        seen.add(sid)
        row = catalog.by_id.get(sid)
        name = row.name if row else entry.get("name")
        if not isinstance(name, str) or not name.strip():
            errors[f"{path}.{index}"] = "UNKNOWN_ITEM"
            continue
        found.append((entry, {"id": sid, "name": CONTROL.sub(" ", name)[:NAME_LENGTH]}, row))
    return found


def clean_discount(payload: Any, catalog: Any) -> tuple[dict, dict[str, str]]:
    if not isinstance(payload, dict):
        return {}, {"": "INVALID"}
    errors: dict[str, str] = {}
    result: dict[str, Any] = {name: _title(payload, name, errors)
                              for name in ("title_ka", "title_en")}
    kind = payload.get("kind")
    if kind not in ("percent", "price"):
        errors["kind"] = "INVALID"
    result["kind"] = kind
    percent = None
    if kind == "percent":
        value = amount(payload.get("percent"))
        if value is None or value > 90 or value != value.quantize(Decimal("0.1")):
            errors["percent"] = "REQUIRED" if payload.get("percent") in (None, "") else "INVALID"
        else:
            percent = float(value)
    result["percent"] = percent
    items = []
    for index, (entry, stored, row) in enumerate(
            _rows(payload.get("items"), catalog, errors, "items", MAX_ITEMS)):
        if kind == "price":
            path = f"items.{index}.price"
            price = _price(entry.get("price"), errors, path)
            size = pack_size(row.name) if row else 1.0
            listed = _piece(row.price, size) if row and size else None
            if price is not None and size is None:
                errors[path] = "NO_PACK_SIZE"
            elif price is not None and listed is not None and Decimal(str(price)) >= listed:
                errors[path] = "NOT_LOWER"
            stored["price"] = price
        items.append(stored)
    result["items"] = items
    result["starts_at"], result["ends_at"] = _period(payload, errors)
    result["is_published"] = _published(payload, errors)
    return result, errors


def _clean_line(line: Any, catalog: Any, services: set[int], errors: dict, path: str) -> dict:
    kind = line.get("kind") if isinstance(line, dict) else None
    if kind == "service":
        service_id = line.get("service_id")
        if isinstance(service_id, bool) or service_id not in services:
            errors[f"{path}.service_id"] = "REQUIRED" if service_id is None else "INVALID"
        return {"kind": kind, "service_id": service_id}
    if kind not in ("oil", "part"):
        errors[path] = "INVALID"
        return {}
    rows = _rows(line.get("items"), catalog, errors, f"{path}.items", MAX_LINE_ITEMS)
    result: dict[str, Any] = {"kind": kind, "items": [stored for _, stored, _ in rows]}
    if kind == "part":
        for name in ("label_ka", "label_en"):
            result[name] = _title(line, name, errors, LABEL_LENGTH, path=f"{path}.{name}")
        return result
    litres = amount(line.get("litres"))
    if litres is None or litres > MAX_LITRES or (litres * 2) % 1:
        errors[f"{path}.litres"] = "REQUIRED" if line.get("litres") in (None, "") else "INVALID"
    else:
        result["litres"] = float(litres)
    titles = set()
    for _, stored, row in rows:
        name = row.name if row else stored["name"]
        if not is_oil(name):
            errors[f"{path}.items"] = "NOT_AN_OIL"
        elif oil_pack(name) is None:
            errors[f"{path}.items"] = "NO_PACK_SIZE"
        titles.add(oil_title(name).casefold())
    # The packs of one oil: a quantity is never made up from two different oils.
    if len(titles) > 1 and f"{path}.items" not in errors:
        errors[f"{path}.items"] = "MIXED_OILS"
    return result


def clean_bundle(payload: Any, catalog: Any,
                 services: set[int]) -> tuple[dict, dict[str, str]]:
    if not isinstance(payload, dict):
        return {}, {"": "INVALID"}
    errors: dict[str, str] = {}
    result: dict[str, Any] = {name: _title(payload, name, errors)
                              for name in ("title_ka", "title_en")}
    result["cars"] = _title(payload, "cars", errors, CARS_LENGTH, required=False)
    result["price"] = _price(payload.get("price"), errors, "price")
    lines = payload.get("lines")
    if not isinstance(lines, list) or len(lines) < 2:
        errors["lines"] = "TOO_FEW" if isinstance(lines, list) else "REQUIRED"
        lines = lines if isinstance(lines, list) else []
    if len(lines) > MAX_LINES:
        errors["lines"] = "TOO_MANY"
        lines = []
    result["lines"] = [_clean_line(line, catalog, services, errors, f"lines.{index}")
                       for index, line in enumerate(lines)]
    if sum(len(line.get("items") or []) for line in result["lines"]) > MAX_ITEMS:
        errors["lines"] = "TOO_MANY"
    result["starts_at"], result["ends_at"] = _period(payload, errors)
    result["is_published"] = _published(payload, errors)
    return result, errors


# -- the cached copy customers are served from ----------------------------------------------


class OfferStore:
    """The stored discounts, bundles and services, reloaded every ``ttl`` seconds. A read
    that fails keeps the last good copy; with no database there are no offers."""

    def __init__(self, repository: Any = None, *,
                 clock: Callable[[], float] = time.monotonic, ttl: float = 30.0) -> None:
        self.repository, self.clock, self.ttl = repository, clock, ttl
        self._lock = Lock()
        self._data: dict = {"discounts": [], "bundles": [], "services": []}
        self._loaded = float("-inf")

    def invalidate(self) -> None:
        with self._lock:
            self._loaded = float("-inf")

    def snapshot(self) -> dict:
        with self._lock:
            if self.clock() - self._loaded < self.ttl:
                return self._data
            if self.repository is not None and getattr(self.repository, "configured", False):
                try:
                    self._data = self.repository.load_offers()
                except Exception:
                    LOGGER.warning("offers_unavailable")
            self._loaded = self.clock()
            return self._data

    def prices(self, now: datetime | None = None) -> PriceBook:
        return PriceBook(self.snapshot()["discounts"], now)
