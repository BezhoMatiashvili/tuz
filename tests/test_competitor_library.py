"""The Ad Library client: URLs, the echo check, parsing and what a refusal does."""

from __future__ import annotations

import json
import unittest
from datetime import UTC, datetime

import httpx

from automotive.competitor_library import (
    AdLibraryError,
    LibraryQuery,
    LibrarySession,
    add_days,
    build_library_url,
    check_echo,
    domain_of,
    parse_library_html,
    pt_day,
    read_echo,
    search_ad_library,
)

ECHO = {
    "activeStatus": "active", "country": "GE", "mediaType": "all",
    "searchType": "keyword_unordered", "queryString": "ზეთი", "viewAllPageID": "0",
    "startDate": {"min": None, "max": None},
    "sortData": {"direction": "DESCENDING", "mode": "SORT_BY_RELEVANCY_MONTHLY_GROUPED"},
    "publisherPlatforms": [], "contentLanguages": [], "pageIDs": [],
}


def item(identifier: str, start: int, **extra) -> dict:
    return {"ad_archive_id": identifier, "page_id": "p", "start_date": start,
            "snapshot": {"page_name": "Shop", "caption": "https://www.Shop.ge/oil",
                         "cards": [{"title": "{{product.name}}", "body": "Card",
                                    "caption": "shop.ge"}]}, **extra}


def page(groups: list[list[dict]], *, count: int | None = None, more: bool = False,
         echo: dict | None = None) -> str:
    connection = {"search_results_connection": {
        "count": len(sum(groups, [])) if count is None else count,
        "page_info": {"has_next_page": more},
        "edges": [{"node": {"collated_results": group}} for group in groups]}}
    variables = json.dumps(echo or ECHO)
    return ('<script>{"preloaderID":"adp_AdLibraryFoundationRootQueryRelayPreloader_1",'
            f'"queryID":"9","variables":{variables}}}</script>\n'
            '<script type="application/json" data-sjs>'
            f'{json.dumps({"require": [connection]})}</script>')


class UrlTests(unittest.TestCase):
    def test_every_verified_filter_with_literal_brackets(self):
        url = build_library_url(LibraryQuery(
            kind="keyword", term="ზეთის შეცვლა", advertiser_id="42", media_type="meme",
            sort_recent=True, start_date=("2020-01-01", "2026-09-26"), platform="instagram",
            language="ka"))
        self.assertTrue(url.startswith(
            "https://www.facebook.com/ads/library/?active_status=active&ad_type=all&country=GE"
            "&is_targeted_country=false&media_type=meme&q="))
        self.assertIn("%20", url)
        for part in ("search_type=keyword_unordered", "sort_data[mode]=relevancy_monthly_grouped",
                     "sort_data[direction]=desc", "start_date[min]=2020-01-01",
                     "start_date[max]=2026-09-26", "publisher_platforms[0]=instagram",
                     "content_languages[0]=ka", "page_ids[0]=42"):
            self.assertIn(part, url)
        self.assertTrue(build_library_url(LibraryQuery(kind="page", page_id="105844048498538"))
                        .endswith("search_type=page&view_all_page_id=105844048498538"))

    def test_a_window_needs_min_before_max(self):
        for window in (("2026-07-29", "2026-07-29"), ("2026-07-30", "2026-07-29")):
            with self.assertRaises(ValueError):
                build_library_url(LibraryQuery(kind="page", page_id="1", start_date=window))

    def test_days_are_pacific_time_days(self):
        self.assertEqual(pt_day(datetime(2026, 9, 27, 7, 0, tzinfo=UTC)), "2026-09-27")
        self.assertEqual(pt_day(datetime(2026, 9, 27, 6, 59, tzinfo=UTC)), "2026-09-26")
        self.assertEqual(pt_day(datetime(2026, 12, 1, 8, 0, tzinfo=UTC)), "2026-12-01")
        self.assertEqual(add_days("2026-09-30", 1), "2026-10-01")
        self.assertEqual(add_days("2026-03-01", -1), "2026-02-28")


class EchoTests(unittest.TestCase):
    def test_dropped_filters_and_foreign_searches_are_flagged(self):
        ok = check_echo(LibraryQuery(kind="keyword", term=" ზეთი ", sort_recent=True), ECHO)
        self.assertEqual((ok.foreign, ok.dropped, ok.problems), (False, [], []))
        window = check_echo(LibraryQuery(kind="keyword", term="ზეთი",
                                         start_date=("2020-01-01", "2026-09-26")), ECHO)
        self.assertEqual((window.dropped, window.foreign), (["startDate"], False))
        self.assertEqual(check_echo(LibraryQuery(kind="keyword", term="ზეთი", media_type="none"),
                                    ECHO).dropped, ["mediaType"])
        self.assertTrue(check_echo(LibraryQuery(kind="keyword", term="Castrol"), ECHO).foreign)
        other = {**ECHO, "searchType": "page", "viewAllPageID": "7", "startDate": None,
                 "sortData": None}
        self.assertEqual(check_echo(LibraryQuery(kind="page", page_id="7"), other).dropped, [])
        self.assertEqual(check_echo(LibraryQuery(kind="page", page_id="7"), None).dropped,
                         ["echo"])


class ParseTests(unittest.TestCase):
    def test_echo_and_results_are_read_from_the_page(self):
        html = page([[item("1", 1790492400, is_aaa_eligible=True, total_active_time="oops")],
                     [item("2", 1790406000), item("3", 1789542000)]], count=3,
                    echo={**ECHO, "startDate": {"min": "2020-01-01", "max": "2026-09-26"}})
        self.assertEqual(read_echo(html)["startDate"]["max"], "2026-09-26")
        result = parse_library_html(html, LibraryQuery(
            kind="keyword", term="ზეთი", sort_recent=True,
            start_date=("2020-01-01", "2026-09-26")))
        self.assertFalse(result.echo_mismatch)
        self.assertEqual((result.total, result.has_more, len(result.ads), result.dropped),
                         (3, False, 3, 0))
        # The last group's FIRST ad (id 2), not its older sibling (id 3).
        self.assertEqual(result.last_group_start, datetime.fromtimestamp(1790406000, UTC))
        first = result.ads[0]
        self.assertEqual(first.landing_domain, "shop.ge")
        self.assertIs(first.flags.is_aaa_eligible, True)
        self.assertIsNone(first.flags.total_active_time_sec)  # a wrong type blanks the field
        self.assertEqual(first.cards[0].body, "Card")
        self.assertIsNone(first.cards[0].title)  # a {{template}} is not copy

    def test_unreadable_results_are_counted_not_hidden(self):
        html = page([[item("1", 1790492400), {"ad_archive_id": 7, "page_id": "p"}]])
        result = parse_library_html(html)
        self.assertEqual((len(result.ads), result.dropped), (1, 1))

    def test_media_prefers_the_smaller_image_and_keeps_the_poster(self):
        ad = item("1", 1790492400)
        ad["snapshot"].update({
            "images": [{"original_image_url": "https://x/original.jpg",
                        "resized_image_url": "https://x/small.jpg"}],
            "videos": [{"video_sd_url": "https://x/v.mp4", "video_hd_url": "https://x/hd.mp4",
                        "video_preview_image_url": "https://x/p.jpg"}]})
        media = parse_library_html(page([[ad]])).ads[0].media
        self.assertEqual([(m.kind, m.url, m.poster_url) for m in media],
                         [("video", "https://x/v.mp4", "https://x/p.jpg"),
                          ("image", "https://x/small.jpg", None)])

    def test_captcha_and_a_changed_layout_are_errors_not_empty_results(self):
        with self.assertRaises(AdLibraryError) as raised:
            parse_library_html('..."xfb_ad_library_is_captcha_required":true...')
        self.assertEqual(raised.exception.kind, "captcha")
        with self.assertRaises(AdLibraryError) as raised:
            parse_library_html("<html><title>Ad Library</title></html>")
        self.assertEqual(raised.exception.kind, "layout")

    def test_landing_domains_are_hosts_and_nothing_else(self):
        self.assertEqual(domain_of("smart.shop.com"), "smart.shop.com")
        self.assertEqual(domain_of("https://pcshop.ge/ka-ge/deals/"), "pcshop.ge")
        self.assertIsNone(domain_of("Send message"))
        self.assertIsNone(domain_of(""))


CHALLENGE = "<script>fetch('/__rd_verify_abc?x=1',{method:'POST'})</script>"


def session(handler) -> tuple[LibrarySession, list[tuple[str, str]]]:
    seen: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return handler(request, len(seen))

    client = httpx.Client(transport=httpx.MockTransport(respond), trust_env=False)
    return LibrarySession(gap=(0.0, 0.0), pause=lambda seconds: None, client=client), seen


class SessionTests(unittest.TestCase):
    QUERY = LibraryQuery(kind="keyword", term="ზეთი", sort_recent=True)

    def test_the_challenge_is_answered_once_and_the_page_is_read(self):
        def handler(request, number):
            if request.method == "POST":
                return httpx.Response(200, headers={"set-cookie": "rd_challenge=1; Path=/"})
            if number == 1:
                return httpx.Response(403, text=CHALLENGE)
            self.assertIn("rd_challenge=1", request.headers.get("cookie", ""))
            return httpx.Response(200, text=page([[item("1", 1790492400)]]))

        client, seen = session(handler)
        result = search_ad_library(self.QUERY, client)
        self.assertEqual(len(result.ads), 1)
        self.assertEqual([method for method, _ in seen], ["GET", "POST", "GET"])
        self.assertEqual(seen[1][1], "/__rd_verify_abc")

    def test_a_refusal_that_survives_the_challenge_ends_the_read(self):
        client, seen = session(lambda request, number: httpx.Response(403, text=CHALLENGE))
        with self.assertRaises(AdLibraryError) as raised:
            client.fetch_html("https://www.facebook.com/ads/library/?x=1")
        self.assertEqual(raised.exception.kind, "challenge")
        # One GET, the challenge POST and one GET: no second identity is tried.
        self.assertEqual([method for method, _ in seen], ["GET", "POST", "GET"])

    def test_other_statuses_are_http_errors(self):
        client, _ = session(lambda request, number: httpx.Response(500, text="no"))
        with self.assertRaises(AdLibraryError) as raised:
            client.fetch_html("https://www.facebook.com/ads/library/")
        self.assertEqual(raised.exception.kind, "http")

    def test_a_result_less_shell_is_asked_for_once_more(self):
        def handler(request, number):
            return httpx.Response(200, text="<html>shell</html>" if number == 1
                                  else page([[item("1", 1790492400)]]))

        client, seen = session(handler)
        self.assertEqual(len(search_ad_library(self.QUERY, client).ads), 1)
        self.assertEqual(len(seen), 2)

    def test_a_real_layout_change_fails_after_the_second_look(self):
        client, seen = session(lambda request, number: httpx.Response(200, text="<html></html>"))
        with self.assertRaises(AdLibraryError) as raised:
            search_ad_library(self.QUERY, client)
        self.assertEqual((raised.exception.kind, len(seen)), ("layout", 2))

    def test_a_captcha_is_not_retried(self):
        client, seen = session(lambda request, number: httpx.Response(
            200, text='"xfb_ad_library_is_captcha_required":true'))
        with self.assertRaises(AdLibraryError) as raised:
            search_ad_library(self.QUERY, client)
        self.assertEqual((raised.exception.kind, len(seen)), ("captcha", 1))

    def test_an_oversized_answer_is_refused(self):
        import automotive.competitor_library as library
        previous, library.MAX_BODY_BYTES = library.MAX_BODY_BYTES, 1000
        try:
            client, _ = session(lambda request, number: httpx.Response(200, text="x" * 5000))
            with self.assertRaises(AdLibraryError):
                client.fetch_html("https://www.facebook.com/ads/library/")
        finally:
            library.MAX_BODY_BYTES = previous


if __name__ == "__main__":
    unittest.main()
