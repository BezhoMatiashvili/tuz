"""Disposable dashboard for browser checks; all data and external services are test doubles.

Run with ``python -m tests.browser.admin_fixture_server --port 8792``. Never loads .env.
"""

from __future__ import annotations

import argparse
import copy
import random
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import uvicorn

from automotive.api import create_app
from automotive.chat_log import SCHEMA as CHAT_LOG_SCHEMA
from automotive.config import Settings
from automotive.site_catalog import Catalog
from automotive.site_content import DEFAULT_SECTIONS
from tests.test_site_admin import SERVICE
from tests.test_site_catalog import ROWS, row
from tests.test_site_guard import (
    FakeSiteRepository,
    LegacyInventory,
    NoSearch,
    QuietChat,
    RecordingBuckets,
    StaticVin,
)
from tests.test_site_live import KEY, WEB, FakeLiveStore, alert, chat, message
from tests.test_site_meta_activity import FakeStore, Features
from tests.test_site_meta_admin import PSID, SETTINGS, FakeGraph, FakeMetaStore

NOW = datetime.now(UTC)
LONG_NAME = "სატესტო მომხმარებელი Test Customer " + "LongName" * 8


class BrowserLiveStore(FakeLiveStore):
    def __init__(self):
        super().__init__()
        self.alerts = [alert(1, name=LONG_NAME, created_at=NOW, updated_at=NOW)]
        self.rows = {
            KEY: chat(name=LONG_NAME, last_at=NOW),
            WEB: chat(WEB, last_at=NOW, alerts=[], channel="web"),
        }
        self.messages = [
            {**message(i), "body": f"Message {i}: ნაწილების შესახებ კითხვა და პასუხი. "
             + ("https://example.test/" + "part" * 60 if i % 5 == 0 else "Sample response."),
             "sender": "customer" if i % 2 else "bot", "at": NOW + timedelta(seconds=i)}
            for i in range(1, 81)
        ]

    def pulse(self):
        return {**super().pulse(), "stamp": NOW,
                "open": {"part_not_found": 1, "total": 1}, "cursor": {"m": 80, "w": 0}}

    def feed(self, after_m, after_w):
        return {"messages": [], "chats": self.rows, "cursor": {"m": 80, "w": 0}}

    def chats(self, filter="all", limit=40):
        return [copy.deepcopy(item) for item in self.rows.values()
                if filter == "all" or (filter == "off" and not item["bot_enabled"])]

    def chat(self, key, limit=50, before=None):
        if key not in self.rows:
            return None
        end = int(before[1:]) - 1 if before else len(self.messages)
        return {"chat": copy.deepcopy(self.rows[key]),
                "alerts": copy.deepcopy(self.alerts) if key == KEY else [],
                "messages": [{**item, "key": key} for item in self.messages[max(0, end-limit):end]],
                "has_older": end > limit}

    def set_bot(self, key, enabled, actor, *, version=None, client_ip=None):
        item = self.rows.get(key)
        if item is None:
            return None
        item.update(bot_enabled=enabled, version=item["version"] + 1)
        return {name: item[name] for name in ("key", "bot_enabled", "version")}


# Sample shop data so every chart has something to draw. All of it is invented.
BRANDS = ("SATO", "MANN", "BOSCH", "NGK", "KYB", "SAKURA", "BREMBO", "DENSO", "VALEO",
          "FEBI", "GATES", "MOBIL")
CARS = ("TOYOTA CAMRY 2012-2017", "TOYOTA PRIUS 2009-2020", "HYUNDAI SONATA 2015-2019",
        "HYUNDAI ELANTRA 2011-2016", "MERCEDES W212 2009-2016", "BMW E90 2005-2011",
        "HONDA CR-V 2007-2011", "KIA OPTIMA 2016-2020", "NISSAN ROGUE 2014-2020",
        "SUBARU FORESTER 2013-2018", "LEXUS RX 2010-2015", "FORD ESCAPE 2013-2019")
PARTS = (("ზეთის ფილტრი", 14, 220), ("ჰაერის ფილტრი", 28, 150),
         ("სალონის ფილტრი", 22, 120), ("სამუხრუჭე ხუნდი", 90, 190),
         ("სამუხრუჭე დისკი", 160, 70), ("ამორტიზატორი", 240, 80), ("სანთელი", 12, 110),
         ("აკუმულატორი", 320, 20), ("ანტიფრიზი", 30, 40), ("ნათურა", 8, 90),
         ("მინის საწმენდი", 24, 50), ("საკისარი", 70, 130))
OILS = (("MOBIL-1 0W-20", 28), ("MOBIL-1 5W-30", 30), ("SHELL HELIX 5W-40", 22),
        ("CASTROL EDGE 5W-30", 32))


def sample_stock(rng: random.Random) -> list[dict]:
    rows, number = [], 0

    def add(name: str, car: str, brand: str, price: float, store: int, warehouse: int) -> None:
        nonlocal number
        number += 1
        rows.append(row(f"demo-{number}", name, car, brand, f"{price:.2f}", str(store),
                        str(warehouse), code=f"DM-{number:04d}", seen=NOW))

    for name, base, count in PARTS:
        for _ in range(count):
            brand = rng.choices(BRANDS[:-1], weights=range(len(BRANDS) - 1, 0, -1))[0]
            add(name, rng.choice(CARS), brand, base * rng.uniform(0.5, 2.6),
                rng.choice((0, 0, 1, 2, 3, 6)), rng.choice((0, 0, 0, 2, 4, 9)))
    for title, per_litre in OILS:
        for litres in (1, 4):
            add(f"ძრავის ზეთი {title} {litres}L", "UNIVERSAL", "MOBIL", per_litre,
                rng.randint(8, 40), rng.randint(0, 60))
    return rows


class DemoRepository(FakeSiteRepository):
    """The test double, with the trade reports cut to the days asked for."""

    def trade_daily(self, days: int = 30):
        self._call("trade_daily")
        first = (NOW - timedelta(days=days - 1)).date().isoformat()
        return {key: [entry for entry in value if entry["day"] >= first]
                if key != "since" else value for key, value in self.trade.items()}

    def trade_previous(self, days: int = 30):
        self._call("trade_previous")
        last = (NOW - timedelta(days=days - 1)).date().isoformat()
        first = (NOW - timedelta(days=2 * days - 1)).date().isoformat()
        window = [entry for entry in self.trade["sales"] if first <= entry["day"] < last]
        return {"units": sum(entry["units"] for entry in window),
                "amount": sum(entry["amount"] for entry in window)}


def sample_trade(rng: random.Random, ids: list[str]) -> tuple[dict, list[dict]]:
    sales, purchases = [], []
    for back in range(89, -1, -1):
        moment = NOW - timedelta(days=back)
        day = moment.date().isoformat()
        units = round((38 + (89 - back) * 0.22) * rng.uniform(0.6, 1.35)
                      * (0.55 if moment.weekday() == 6 else 1))
        sales.append({"day": day, "units": units, "amount": round(units * rng.uniform(31, 46), 2)})
        if back % 6 == 0:
            purchases.append({"day": day, "units": rng.randint(120, 310)})
    sellers = [{"source_product_id": sid, "units": 61 - 4 * place,
                "amount": round((61 - 4 * place) * rng.uniform(18, 90), 2)}
               for place, sid in enumerate(rng.sample(ids, 10))]
    return {"sales": sales, "purchases": purchases, "since": NOW - timedelta(days=89)}, sellers


def sample_chat_log(path: Path, rng: random.Random, per_day: int) -> str:
    topics = ("ზეთის ფილტრი", "ძრავის ზეთი", "სამუხრუჭე ხუნდი", "ამორტიზატორი", "სანთელი",
              "აკუმულატორი", "hello")
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(CHAT_LOG_SCHEMA)
        for back in range(29, -1, -1):
            for turn in range(max(0, per_day + rng.randint(-4, 6))):
                conn.execute(
                    "INSERT INTO turns (session_id, turn_index, started_at, duration_ms, "
                    "language, question, answer, status, category) "
                    "VALUES ('demo', ?, ?, 900, 'ka', '', '', 'OK', ?)",
                    (turn, (NOW - timedelta(days=back, minutes=turn)).timestamp(),
                     rng.choices(topics, weights=(9, 8, 6, 4, 3, 2, 2))[0]))
    return str(path)


def sample_facebook(features: Features, rng: random.Random) -> None:
    days = [(NOW - timedelta(days=back)).date().isoformat() for back in range(29, -1, -1)]
    features.followers = [{"day": day, "followers": 1180 + place * 6 + rng.randint(0, 5)}
                          for place, day in enumerate(days)]
    features.metrics["page_media_view"] = [{"day": day, "value": rng.randint(300, 900)}
                                           for day in days]
    features.metrics["page_total_media_view_unique"] = [
        {"day": day, "value": rng.randint(150, 480)} for day in days]
    features.daily = [{"day": day, "currency": "GEL", "spend": round(rng.uniform(9, 31), 2),
                       "messaging_started": rng.randint(2, 11)} for day in days]


def sample_offers(repository: FakeSiteRepository, stock: list[dict]) -> None:
    """Two bundles that sell, one hidden for want of stock, and two discounts. All invented."""
    def pick(name: str, car: str = "", in_stock: bool = True, count: int = 3) -> list[dict]:
        found = [entry for entry in stock if entry["product_name"].startswith(name)
                 and (float(entry["stock_store"]) + float(entry["stock_tuz11"]) > 0) == in_stock]
        # Rows for the named car first; the sample list may hold too few of them.
        found.sort(key=lambda entry: car not in entry["product_model"])
        return [{"id": entry["source_product_id"], "name": entry["product_name"]}
                for entry in found[:count]]

    week = {day: ["10:00", "19:00"] for day in ("mo", "tu", "we", "th", "fr", "sa")}
    change = repository.create_service({
        **SERVICE, "icon": "drop", "title_ka": "ზეთის შეცვლა", "title_en": "Oil change",
        "price_from": 30, "price_is_fixed": True, "duration_minutes": 30, "hours": week})
    brakes = repository.create_service({
        **SERVICE, "icon": "disc", "title_ka": "ხუნდებისა და დისკების შეცვლა",
        "title_en": "Pad and disc fitting", "price_from": 60, "duration_minutes": 90,
        "hours": {day: week[day] for day in ("mo", "we", "fr")}})
    common = {"starts_at": None, "ends_at": None, "is_published": True}

    def bundle(title_ka: str, title_en: str, cars: str, price: float, lines: list) -> None:
        repository.create_offer("bundles", {**common, "title_ka": title_ka,
                                            "title_en": title_en, "cars": cars, "price": price,
                                            "lines": lines})

    def oil(name: str, litres: float) -> dict:
        return {"kind": "oil", "litres": litres, "items": pick(f"ძრავის ზეთი {name}")}

    def part(ka: str, en: str, items: list[dict]) -> dict:
        return {"kind": "part", "label_ka": ka, "label_en": en, "items": items}

    def service(row: dict) -> dict:
        return {"kind": "service", "service_id": row["service_id"]}

    bundle("პრიუსის ზეთის სერვისი", "Prius oil service", "TOYOTA PRIUS 2009-2020", 139,
           [oil("MOBIL-1 0W-20", 4),
            part("ზეთის ფილტრი", "Oil filter", pick("ზეთის ფილტრი", "PRIUS")),
            service(change)])
    bundle("ზეთის გამოცვლა Camry", "Camry oil change", "TOYOTA CAMRY 2012-2017", 135,
           [oil("SHELL HELIX 5W-40", 5),
            part("ზეთის ფილტრი", "Oil filter", pick("ზეთის ფილტრი", "CAMRY", count=2)),
            service(change)])
    bundle("E90 მუხრუჭები", "E90 brake pack", "BMW E90 2005-2011", 299,
           [part("წინა ხუნდები", "Front brake pads", pick("სამუხრუჭე ხუნდი", "E90", count=1)),
            part("წინა დისკები", "Front brake discs",
                 pick("სამუხრუჭე დისკი", "E90", in_stock=False, count=1)),
            service(brakes)])
    ends = NOW + timedelta(days=5)
    repository.create_offer("discounts", {
        **common, "ends_at": ends, "title_ka": "ზამთრის ფილტრები", "title_en": "Winter filters",
        "kind": "percent", "percent": 15.0,
        "items": pick("ჰაერის ფილტრი", count=4) + pick("სალონის ფილტრი", count=3)})
    repository.create_offer("discounts", {
        **common, "title_ka": "სანთლები აქციაზე", "title_en": "Spark plugs",
        "kind": "price", "percent": None,
        "items": [{**item, "price": 5.9} for item in pick("სანთელი", count=3)]})


def build_app(port: int, case: unittest.TestCase):
    rng = random.Random(1886)
    folder = tempfile.TemporaryDirectory()
    case.addCleanup(folder.cleanup)
    repository = DemoRepository()
    for username, role in (("boss", "admin"), ("worker", "employee")):
        user = repository.add_user(username, role)
        repository.users[user["user_id"]]["display_name"] = LONG_NAME
    for key, document in DEFAULT_SECTIONS.items():
        repository.save_section(key, document, 0, 1)
    for i in range(3):
        repository.create_service({**SERVICE, "title_en": f"Diagnostics {i + 1}"})
    repository.runs = [{"run_id": 1, "status": "succeeded", "finished_at": NOW}]
    stock = sample_stock(rng)
    repository.trade, repository.sellers = sample_trade(
        rng, [entry["source_product_id"] for entry in stock])
    repository.audit({"user_id": 1, "username": "boss"}, "content.updated", "hero", {})
    sample_offers(repository, stock)
    catalog = Catalog.from_rows(ROWS + stock + [
        row(f"sample-{i}", "სატესტო ნაწილი " + "LongPart" * 12,
            "TOYOTA CAMRY 2012-2017", "SATO", "45.5", "3", "0", code=f"PART-{i}")
        for i in range(70)
    ])
    meta = FakeMetaStore()
    meta.add_thread(PSID, name=LONG_NAME, last=NOW)
    for i in range(12):
        meta.add_message(PSID, "customer" if i % 2 else "bot",
                         "სატესტო შეტყობინება " + "https://example.test/" + "long" * 40,
                         NOW + timedelta(seconds=i))
    features = Features()
    sample_facebook(features, rng)
    features.install(case)
    settings = replace(Settings(), staff_auth=True, automotive_cache_path="",
                       chat_log_path=sample_chat_log(Path(folder.name) / "staff.sqlite3", rng, 7),
                       site_chat_log_path=sample_chat_log(
                           Path(folder.name) / "site.sqlite3", rng, 12),
                       fuchs_enabled=False, shell_enabled=False, pakelo_enabled=False,
                       jsfilter_enabled=False,
                       allowed_origins=(f"http://127.0.0.1:{port}",))
    app = create_app(settings=settings, repository=LegacyInventory(), vin_service=StaticVin(),
                      chat_service=QuietChat(), search_service=NoSearch(), site={
                          "repository": repository, "catalog": catalog,
                          "buckets": RecordingBuckets(), "live": {"store": BrowserLiveStore()},
                          "meta": {"store": meta, "graph": FakeGraph(), "meta_settings": SETTINGS},
                          "meta_activity": {"store": FakeStore(), "graph": object(),
                                            "meta_settings": SETTINGS},
                      })
    @app.get("/__dashboard_fixture")
    def fixture_info():
        return {"fixture": True, "sections": list(DEFAULT_SECTIONS), "live": [KEY, WEB],
                "facebook": PSID}

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8792)
    args = parser.parse_args()
    if args.port == 8767:
        parser.error("Use a disposable port, not the shop's port 8767")
    fixture_case = unittest.TestCase()
    try:
        uvicorn.run(build_app(args.port, fixture_case), host="127.0.0.1", port=args.port,
                    lifespan="off", log_level="warning", access_log=False)
    finally:
        fixture_case.doCleanups()
