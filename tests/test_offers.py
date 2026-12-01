"""Discounts and bundles: the price rule, bundle states, chat words, validation, the admin API."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from automotive import offers
from automotive.assistant import PRICE as ASSISTANT_PRICE
from automotive.site_catalog import Catalog
from automotive.site_content import clean_service
from tests.test_site_admin import SERVICE, AdminCase
from tests.test_site_catalog import row

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
FILTER_NAME = "ზეთის ფილტრი"
ROWS = [
    # An oil's price and stock are per litre; its pack is what the name states.
    row("oil1", "ძრავის ზეთი MOBIL-1 0W-20 1L", "UNIVERSAL", "MOBIL", "30", "3", "0"),
    row("oil4", "ძრავის ზეთი MOBIL-1 0W-20 4L", "UNIVERSAL", "MOBIL", "28", "8", "0"),
    row("other", "ძრავის ზეთი SHELL HELIX 5W-40 4L", "UNIVERSAL", "SHELL", "22", "40", "0"),
    row("two", "ძრავის ზეთი CASTROL 5W-30 1L 4L", "UNIVERSAL", "CASTROL", "20", "10", "0"),
    row("f1", FILTER_NAME, "TOYOTA PRIUS 2009-2020", "SATO", "18", "2", "0", code="F-100"),
    row("f2", FILTER_NAME, "TOYOTA CAMRY 2012-2017", "MANN", "22", "0", "3", code="F-200"),
    row("gone", FILTER_NAME, "HONDA CR-V 2007-2011", "MANN", "10", "0", "0", code="F-300"),
    row("ask", FILTER_NAME, "KIA OPTIMA 2016-2020", "MANN", "0", "5", "0", code="F-400"),
]
CATALOG = Catalog.from_rows(ROWS)
SERVICES = {7: {"service_id": 7, "title_ka": "ზეთის შეცვლა", "title_en": "Oil change",
                "price_from": 30.0, "duration_minutes": 30, "is_published": True,
                "is_paused": False}}


def discount(**changes) -> dict:
    return {"discount_id": 1, "title_ka": "აქცია", "title_en": "Sale", "kind": "percent",
            "percent": 10.0, "items": [{"id": "f1", "name": FILTER_NAME}], "starts_at": None,
            "ends_at": None, "is_published": True, "version": 1, **changes}


def bundle(**changes) -> dict:
    return {"bundle_id": 1, "title_ka": "პრიუსის სერვისი", "title_en": "Prius oil service",
            "cars": "TOYOTA PRIUS 2009-2020", "price": 139.0, "starts_at": None,
            "ends_at": None, "is_published": True, "version": 1, "position": 1,
            "lines": [
                {"kind": "oil", "litres": 4.0, "items": [
                    {"id": "oil1", "name": ROWS[0]["product_name"]},
                    {"id": "oil4", "name": ROWS[1]["product_name"]}]},
                {"kind": "part", "label_ka": "ზეთის ფილტრი", "label_en": "Oil filter", "items": [
                    {"id": "f1", "name": FILTER_NAME}, {"id": "f2", "name": FILTER_NAME}]},
                {"kind": "service", "service_id": 7}],
            **changes}


def viewed(row_: dict, services: dict | None = None, discounts: tuple = (),
           catalog: Catalog = CATALOG) -> dict:
    return offers.bundle_view(row_, catalog, SERVICES if services is None else services,
                              offers.PriceBook(discounts, NOW), NOW)


class PriceRuleTests(unittest.TestCase):
    def deal(self, sid: str, *discounts: dict):
        item = CATALOG.by_id[sid]
        return offers.PriceBook(discounts, NOW).deal(sid, item.name, item.price)

    def test_a_percent_is_taken_off_the_list_price(self):
        deal = self.deal("f1", discount(percent=15.0))
        self.assertEqual((deal.price, deal.was, deal.percent, deal.discount_id),
                         (15.3, 18.0, 15, 1))

    def test_a_new_price_for_an_oil_is_the_price_of_one_pack(self):
        # 4 L at 28 a litre is 112; a new pack price of 99 is 24.75 a litre.
        deal = self.deal("oil4", discount(kind="price", percent=None, items=[
            {"id": "oil4", "price": 99.0}]))
        self.assertEqual((deal.price, deal.percent), (24.75, 12))
        # A pack price that does not divide evenly still comes back to the cent.
        three = Catalog.from_rows([row("o3", "ძრავის ზეთი X 5W-30 3L", "", "X", "40", "9", "0")])
        item = three.by_id["o3"]
        found = offers.PriceBook([discount(kind="price", percent=None,
                                           items=[{"id": "o3", "price": 100.0}])], NOW).deal(
            "o3", item.name, item.price)
        self.assertEqual(offers.item_view(item, offers.PriceBook([discount(
            kind="price", percent=None, items=[{"id": "o3", "price": 100.0}])], NOW))
            ["deal_price"], 100.0)
        self.assertAlmostEqual(found.price * 3, 100.0, places=4)

    def test_an_oil_with_two_stated_sizes_takes_a_percent_but_not_a_pack_price(self):
        items = [{"id": "two", "price": 50.0}]
        self.assertIsNone(self.deal("two", discount(kind="price", percent=None, items=items)))
        self.assertEqual(self.deal("two", discount(items=items)).price, 18.0)

    def test_the_lowest_price_wins_and_nothing_is_ever_raised(self):
        low = discount(discount_id=2, kind="price", percent=None,
                       items=[{"id": "f1", "price": 12.0}])
        self.assertEqual(self.deal("f1", discount(), low).discount_id, 2)
        higher = discount(kind="price", percent=None, items=[{"id": "f1", "price": 18.0}])
        self.assertIsNone(self.deal("f1", higher))
        higher["items"][0]["price"] = 25.0
        self.assertIsNone(self.deal("f1", higher))
        # A row without a price keeps "price on request".
        self.assertIsNone(self.deal("ask", discount(items=[{"id": "ask"}])))

    def test_only_published_discounts_inside_their_dates_count(self):
        for changes, counts in (
                ({}, True), ({"is_published": False}, False),
                ({"starts_at": NOW + timedelta(days=1)}, False),
                ({"ends_at": NOW}, False),
                ({"starts_at": NOW, "ends_at": NOW + timedelta(seconds=1)}, True)):
            with self.subTest(changes=changes):
                self.assertEqual(self.deal("f1", discount(**changes)) is not None, counts)


class BundleTests(unittest.TestCase):
    def test_a_selling_bundle_compares_with_the_cheapest_way_to_buy_it_separately(self):
        view = viewed(bundle())
        self.assertEqual((view["state"], view["reasons"]), ("selling", []))
        # Oil: one 4 L pack (112), the cheapest filter in stock (18), the service (30).
        self.assertEqual([line["amount"] for line in view["lines"]], [112.0, 18.0, 30.0])
        self.assertEqual((view["separately"], view["saves"], view["price"]),
                         (160.0, 21.0, 139.0))
        self.assertEqual(view["lines"][0]["packs"], [{"litres": 4.0, "price": 112.0, "count": 1}])
        self.assertEqual(view["lines"][1]["in_stock"], 2)

    def test_discounted_rows_make_separately_cheaper(self):
        view = viewed(bundle(), discounts=(discount(percent=50.0),))
        self.assertEqual((view["lines"][1]["amount"], view["separately"], view["saves"]),
                         (9.0, 151.0, 12.0))

    def test_no_stamp_when_it_is_not_cheaper_or_a_price_is_unknown(self):
        self.assertIsNone(viewed(bundle(price=160.0))["saves"])
        unpriced = {7: {**SERVICES[7], "price_from": None}}
        view = viewed(bundle(), services=unpriced)
        self.assertEqual((view["separately"], view["saves"], view["state"]),
                         (None, None, "selling"))

    def test_anything_missing_hides_the_bundle_and_says_why(self):
        lines = bundle()["lines"]
        too_much = [{**lines[0], "litres": 20.0}, *lines[1:]]
        no_filter = [lines[0], {**lines[1], "items": [{"id": "gone", "name": FILTER_NAME}]},
                     lines[2]]
        left = [lines[0], {**lines[1], "items": [{"id": "sold", "name": "Old filter"}]},
                lines[2]]
        for changes, services, expected in (
                ({"lines": too_much}, None, [("OUT_OF_STOCK", 0)]),
                ({"lines": no_filter}, None, [("OUT_OF_STOCK", 1)]),
                ({"lines": left}, None, [("MISSING_ITEM", 1)]),
                ({}, {7: {**SERVICES[7], "is_paused": True}}, [("SERVICE_PAUSED", 2)]),
                ({}, {7: {**SERVICES[7], "is_published": False}}, [("SERVICE_HIDDEN", 2)]),
                ({}, {}, [("SERVICE_MISSING", 2)])):
            view = viewed(bundle(**changes), services=services)
            with self.subTest(expected=expected):
                self.assertEqual(view["state"], "hidden")
                self.assertEqual([(r["code"], r["line"]) for r in view["reasons"]], expected)

    def test_oil_stock_counts_whole_packs(self):
        # 3 L in 1 L packs cannot make 4 L; 3 L of a 4 L oil is no pack at all.
        thin = Catalog.from_rows([row("oil1", ROWS[0]["product_name"], "", "M", "30", "3", "0"),
                                  row("oil4", ROWS[1]["product_name"], "", "M", "28", "3", "0"),
                                  ROWS[4]])
        view = viewed(bundle(), catalog=thin)
        self.assertEqual([r["code"] for r in view["reasons"]], ["OUT_OF_STOCK"])
        view = viewed(bundle(lines=[{**bundle()["lines"][0], "litres": 3.0},
                                    bundle()["lines"][1]]), catalog=thin)
        self.assertEqual((view["state"], view["lines"][0]["amount"]), ("selling", 90.0))

    def test_switch_and_dates_decide_the_state_before_stock_does(self):
        for changes, state in (
                ({"is_published": False}, "draft"),
                ({"starts_at": NOW + timedelta(days=2)}, "scheduled"),
                ({"ends_at": NOW - timedelta(days=1)}, "ended")):
            self.assertEqual(viewed(bundle(**changes))["state"], state)
        view = viewed(bundle(ends_at=NOW + timedelta(days=3)))
        self.assertTrue(view["ends_soon"])
        self.assertEqual(view["ends_on"], "2026-12-04")

    def test_the_chat_words_state_the_price_and_the_saving(self):
        view = viewed(bundle())
        self.assertEqual(offers.bundle_message(view, "en"), "\n".join([
            "Prius oil service: ₾139", "• MOBIL-1 0W-20 4 L", "• Oil filter (to fit your car)",
            "• Oil change", "Separately ₾160, you save ₾21"]))
        georgian = offers.bundle_message(view, "ka").replace("\xa0", " ")
        self.assertIn("პრიუსის სერვისი: 139 ₾", georgian)
        self.assertIn("ცალ-ცალკე 160 ₾, ზოგავთ 21 ₾", georgian)
        russian = offers.bundle_message(view, "ru").replace("\xa0", " ")
        self.assertIn("Prius oil service: 139 ₾", russian)
        self.assertIn("под ваш автомобиль", russian)


class ValidationTests(unittest.TestCase):
    def discount_payload(self, **changes) -> dict:
        return {"title_ka": "აქცია", "title_en": "Sale", "kind": "percent", "percent": 15,
                "items": [{"id": "f1"}], "starts_on": "2026-12-01", "ends_on": "2026-12-31",
                "is_published": True, **changes}

    def bundle_payload(self, **changes) -> dict:
        return {"title_ka": "სერვისი", "title_en": "Service", "cars": "TOYOTA PRIUS",
                "price": 139, "lines": [
                    {"kind": "oil", "litres": 4, "items": [{"id": "oil4"}, {"id": "oil1"}]},
                    {"kind": "part", "label_ka": "ფილტრი", "label_en": "Filter",
                     "items": [{"id": "f1"}]},
                    {"kind": "service", "service_id": 7}],
                "starts_on": "", "ends_on": "", "is_published": False, **changes}

    def test_a_discount_is_normalised_with_whole_tbilisi_days(self):
        fields, errors = offers.clean_discount(self.discount_payload(), CATALOG)
        self.assertEqual(errors, {})
        self.assertEqual(fields["items"], [{"id": "f1", "name": FILTER_NAME}])
        self.assertEqual(fields["starts_at"], datetime(2026, 11, 30, 20, tzinfo=UTC))
        self.assertEqual(fields["ends_at"], datetime(2026, 12, 31, 20, tzinfo=UTC))

    def test_discount_errors(self):
        for changes, expected in (
                ({"percent": 0}, {"percent": "INVALID"}),
                ({"percent": 91}, {"percent": "INVALID"}),
                ({"percent": None}, {"percent": "REQUIRED"}),
                ({"items": []}, {"items": "REQUIRED"}),
                ({"items": [{"id": "nope"}]}, {"items.0": "UNKNOWN_ITEM"}),
                ({"ends_on": "2026-11-01"}, {"ends_on": "BEFORE_START"}),
                ({"starts_on": "tomorrow"}, {"starts_on": "INVALID"}),
                ({"title_en": "Everything 5 ₾"}, {"title_en": "HAS_AMOUNT"}),
                ({"kind": "price", "items": [{"id": "f1", "price": 18}]},
                 {"items.0.price": "NOT_LOWER"}),
                ({"kind": "price", "items": [{"id": "oil4", "price": 112}]},
                 {"items.0.price": "NOT_LOWER"}),
                ({"kind": "price", "items": [{"id": "two", "price": 1}]},
                 {"items.0.price": "NO_PACK_SIZE"}),
                ({"kind": "price", "items": [{"id": "f1"}]}, {"items.0.price": "REQUIRED"})):
            with self.subTest(changes=changes):
                self.assertEqual(
                    offers.clean_discount(self.discount_payload(**changes), CATALOG)[1], expected)

    def test_a_row_that_left_the_list_is_kept_under_its_stored_name(self):
        fields, errors = offers.clean_discount(
            self.discount_payload(items=[{"id": "sold", "name": "Old filter"}]), CATALOG)
        self.assertEqual((errors, fields["items"]), ({}, [{"id": "sold", "name": "Old filter"}]))

    def test_bundle_errors(self):
        self.assertEqual(offers.clean_bundle(self.bundle_payload(), CATALOG, {7})[1], {})
        oil, part, service = self.bundle_payload()["lines"]
        for changes, expected in (
                ({"price": ""}, {"price": "REQUIRED"}),
                ({"price": -5}, {"price": "INVALID"}),
                ({"lines": [part]}, {"lines": "TOO_FEW"}),
                ({"lines": [{**oil, "items": [{"id": "oil4"}, {"id": "other"}]}, part]},
                 {"lines.0.items": "MIXED_OILS"}),
                ({"lines": [{**oil, "items": [{"id": "f1"}]}, part]},
                 {"lines.0.items": "NOT_AN_OIL"}),
                ({"lines": [{**oil, "litres": 4.2}, part]}, {"lines.0.litres": "INVALID"}),
                ({"lines": [oil, {**part, "label_en": ""}]}, {"lines.1.label_en": "REQUIRED"}),
                ({"lines": [oil, {**service, "service_id": 8}]},
                 {"lines.1.service_id": "INVALID"}),
                ({"title_ka": "სერვისი 139 ლარი"}, {"title_ka": "HAS_AMOUNT"})):
            with self.subTest(changes=changes):
                self.assertEqual(offers.clean_bundle(
                    self.bundle_payload(**changes), CATALOG, {7})[1], expected)

    def test_names_are_refused_exactly_when_the_assistant_would_see_money(self):
        self.assertEqual(offers.AMOUNT.pattern, ASSISTANT_PRICE.pattern)

    def test_services_only_write_the_extra_fields_they_were_sent(self):
        fields, errors = clean_service({"title_ka": "a", "title_en": "b"})
        self.assertEqual(errors, {})
        self.assertNotIn("hours", fields)
        fields, errors = clean_service({
            "title_ka": "a", "title_en": "b", "price_is_fixed": True, "is_paused": False,
            "duration_minutes": 45, "hours": {"sa": ["10:00", "24:00"], "mo": ["09:00", "18:00"]}})
        self.assertEqual(errors, {})
        self.assertEqual(list(fields["hours"]), ["mo", "sa"])
        self.assertEqual(clean_service({"title_ka": "a", "title_en": "b",
                                        "duration_minutes": ""})[0]["duration_minutes"], None)
        _, errors = clean_service({
            "title_ka": "a 20 ₾", "title_en": "b", "is_paused": 1, "duration_minutes": 2,
            "hours": {"mo": ["18:00", "09:00"], "tu": ["9:00", "10:00"]}})
        self.assertEqual(errors, {"title_ka": "HAS_AMOUNT", "is_paused": "INVALID",
                                  "duration_minutes": "INVALID", "hours.mo": "INVALID",
                                  "hours.tu": "INVALID"})


class OfferStoreTests(unittest.TestCase):
    def test_a_failed_reload_keeps_the_last_good_copy(self):
        class Repository:
            configured = True
            fail = False

            def load_offers(self):
                if self.fail:
                    raise OSError("down")
                return {"discounts": [discount()], "bundles": [], "services": []}

        clock = [0.0]
        repository = Repository()
        store = offers.OfferStore(repository, clock=lambda: clock[0], ttl=30)
        self.assertTrue(store.prices(NOW))
        repository.fail, clock[0] = True, 60.0
        self.assertEqual(len(store.snapshot()["discounts"]), 1)
        self.assertFalse(offers.OfferStore(None).snapshot()["discounts"])


class OfferApiTests(AdminCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.client = self.serve(catalog=Catalog.from_rows(ROWS))
        self.admin = await self.sign_in(self.client, "boss")
        self.employee = await self.sign_in(self.client, "worker")
        self.service = (await self.call("POST", "/api/admin/services", SERVICE)).json()
        self.repo.calls.clear()
        self.repo.audits.clear()

    def payloads(self) -> tuple[dict, dict]:
        sale = {"title_ka": "აქცია", "title_en": "Sale", "kind": "percent", "percent": 50,
                "items": [{"id": "f1"}], "is_published": True}
        pack = {"title_ka": "სერვისი", "title_en": "Service", "price": 139, "lines": [
            {"kind": "oil", "litres": 4, "items": [{"id": "oil4"}]},
            {"kind": "service", "service_id": self.service["service_id"]}],
            "is_published": True}
        return sale, pack

    async def test_an_employee_is_refused_every_offers_route(self):
        sale, pack = self.payloads()
        for method, path, body in (
                ("GET", "/api/admin/offers", None), ("GET", "/api/admin/items", None),
                ("POST", "/api/admin/offers/preview", {"kind": "bundles", "document": pack}),
                ("POST", "/api/admin/bundles", pack), ("PUT", "/api/admin/bundles/1", pack),
                ("DELETE", "/api/admin/bundles/1", None),
                ("PUT", "/api/admin/bundles/1/published", {"version": 1, "is_published": False}),
                ("PUT", "/api/admin/discounts/1/published",
                 {"version": 1, "is_published": False}),
                ("POST", "/api/admin/discounts", sale),
                ("PUT", "/api/admin/discounts/1", sale),
                ("DELETE", "/api/admin/discounts/1", None)):
            response = await self.call(method, path, body, who=self.employee)
            with self.subTest(method=method, path=path):
                self.assert_refused(response, 403, "ADMIN_ONLY")
        self.assertFalse(self.repo.bundles or self.repo.discounts)

    async def test_create_read_change_and_delete(self):
        sale, pack = self.payloads()
        made = (await self.call("POST", "/api/admin/discounts", sale)).json()
        pack_made = (await self.call("POST", "/api/admin/bundles", pack)).json()
        data = (await self.call("GET", "/api/admin/offers")).json()
        self.assertEqual(data["summary"], {"selling": 1, "hidden": 0, "discounted": 1,
                                           "ending": 0})
        self.assertEqual((data["discounts"][0]["items"][0]["now"],
                          data["discounts"][0]["state"]), (9.0, "running"))
        self.assertEqual((data["bundles"][0]["state"], data["bundles"][0]["separately"]),
                         ("selling", 157.0))
        self.assertEqual(data["services"][0]["used_in"], 1)
        path = f"/api/admin/bundles/{pack_made['id']}"
        changed = await self.call("PUT", path, {**pack, "price": 129, "version": 1})
        self.assertEqual(changed.json()["version"], 2)
        stale = await self.call("PUT", path, {**pack, "version": 1})
        self.assert_refused(stale, 409, "VERSION_CONFLICT")
        in_use = await self.call("DELETE", f"/api/admin/services/{self.service['service_id']}")
        self.assert_refused(in_use, 409, "IN_USE")
        self.assertEqual((await self.call("DELETE", path)).status_code, 204)
        self.assertEqual((await self.call(
            "DELETE", f"/api/admin/discounts/{made['id']}")).status_code, 204)
        gone = await self.call("DELETE", path)
        self.assert_refused(gone, 404, "NOT_FOUND")
        self.assertEqual(self.repo.actions(), [
            "discount.created", "bundle.created", "bundle.saved", "bundle.deleted",
            "discount.deleted"])

    async def test_an_offer_that_no_longer_passes_can_still_be_switched_off(self):
        sale = {**self.payloads()[0], "kind": "price", "items": [{"id": "f1", "price": 12}]}
        made = (await self.call("POST", "/api/admin/discounts", sale)).json()
        # The list price falls below the discount's new price: saving it whole is refused.
        cheaper = [row("f1", FILTER_NAME, "TOYOTA PRIUS", "SATO", "10", "2", "0")]
        self.app.state.site.catalog_store.replace(Catalog.from_rows(cheaper))
        path = f"/api/admin/discounts/{made['id']}"
        refused = await self.call("PUT", path, {**sale, "version": 1})
        self.assert_refused(refused, 422, "INVALID_FIELDS", {"items.0.price": "NOT_LOWER"})
        off = await self.call("PUT", f"{path}/published", {"version": 1, "is_published": False})
        self.assertEqual(off.json(), {"id": made["id"], "version": 2})
        self.assertFalse(self.repo.discounts[made["id"]]["is_published"])
        stale = await self.call("PUT", f"{path}/published",
                                {"version": 1, "is_published": True})
        self.assert_refused(stale, 409, "VERSION_CONFLICT")

    async def test_invalid_offers_are_refused_with_field_codes_and_nothing_is_written(self):
        sale, pack = self.payloads()
        response = await self.call("POST", "/api/admin/discounts", {**sale, "percent": 95})
        self.assert_refused(response, 422, "INVALID_FIELDS", {"percent": "INVALID"})
        response = await self.call("POST", "/api/admin/bundles", {**pack, "lines": []})
        self.assert_refused(response, 422, "INVALID_FIELDS", {"lines": "TOO_FEW"})
        self.assertNotIn("create_offer", self.repo.calls)

    async def test_preview_shows_the_ticket_and_the_chat_words_without_saving(self):
        _, pack = self.payloads()
        body = (await self.call("POST", "/api/admin/offers/preview",
                                {"kind": "bundles", "document": pack})).json()
        self.assertEqual((body["errors"], body["view"]["saves"]), ({}, 18.0))
        self.assertIn("Service: ₾139", body["message"]["en"])
        unfinished = (await self.call("POST", "/api/admin/offers/preview", {
            "kind": "bundles", "document": {**pack, "price": "", "title_en": ""}})).json()
        self.assertEqual(unfinished["errors"], {"price": "REQUIRED", "title_en": "REQUIRED"})
        self.assertIsNone(unfinished["message"])
        self.assertNotIn("create_offer", self.repo.calls)

    async def test_the_item_picker_lists_every_row_with_pack_prices(self):
        body = (await self.call("GET", "/api/admin/items", params={"kind": "oil"})).json()
        by_id = {item["id"]: item for item in body["items"]}
        self.assertEqual((by_id["oil4"]["price"], by_id["oil4"]["litres"], by_id["oil4"]["stock"]),
                         (112.0, 4.0, 2))
        self.assertNotIn("f1", by_id)
        found = (await self.call("GET", "/api/admin/items", params={"q": "F-300"})).json()
        self.assertEqual([(item["id"], item["stock"]) for item in found["items"]],
                         [("gone", 0)])


if __name__ == "__main__":
    unittest.main()
