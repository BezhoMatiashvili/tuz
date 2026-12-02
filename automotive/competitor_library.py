"""Reads ads from Meta's public Ad Library page (facebook.com/ads/library).

The official Ad Library API returns ordinary (non-political) ads only when they reached the EU,
so it has nothing for Georgian competitors; the public web page is the only source. It is read
logged out: no Garage token, cookie, app id or Page identity ever goes through this module.

What the page does, and what this client does about it:

* A first request is answered with HTTP 403 and a small JavaScript challenge that POSTs to a path
  the page names; the browser then keeps the cookie it gets back. This client performs that one
  step, once per request, and reuses the cookie for the rest of the session.
* The real page embeds its first 30 results as JSON (`search_results_connection`) with the
  total (`count`) and `page_info.has_next_page`, the only reliable "this was everything" signal.
* Every page echoes the filters the server actually applied. A filter it silently dropped means the
  page is not the search that was asked for (`LibraryResult.echo_mismatch`).

Limits kept on purpose: requests are paced (5-9 s apart), the caller owns the request budget, and a
refusal that survives the challenge, a captcha or a changed layout ends the work with an
AdLibraryError. There is no retry with a fresh identity, no proxy and no captcha solving.

Meta's terms forbid automated collection without its permission, and the page format is
undocumented and can change without notice, so every failure surfaces as an AdLibraryError with a
`kind` instead of as "no ads".
"""

from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

LOGGER = logging.getLogger(__name__)
# httpx logs every request URL at INFO; library searches carry the search terms.
logging.getLogger("httpx").setLevel(logging.WARNING)

LIBRARY_URL = "https://www.facebook.com/ads/library/"
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/151.0.0.0 Safari/537.36")
NAV_HEADERS = {
    "user-agent": USER_AGENT,
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "accept-language": "en-US,en;q=0.9",
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "none",
}
CONNECT_SECONDS = 10.0
READ_SECONDS = 30.0
TOTAL_SECONDS = 60.0
MAX_BODY_BYTES = 12 * 1024 * 1024
GAP_SECONDS = (5.0, 9.0)
PACIFIC = ZoneInfo("America/Los_Angeles")

MEDIA_TYPES = ("all", "video", "meme", "image", "image_and_meme", "none")
PLATFORMS = ("facebook", "instagram", "audience_network", "messenger", "whatsapp", "threads")
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class AdLibraryError(Exception):
    """Why a read failed: http, challenge, captcha, layout or timeout."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


# ─── Ad Library days and URLs ───────────────────────────────────────────────────────────────


def pt_day(moment: datetime) -> str:
    """The Ad Library's day for a moment: Pacific time (start dates sit at 07:00/08:00 UTC).
    Windows are built from this, never from the server's local date."""
    return moment.astimezone(PACIFIC).strftime("%Y-%m-%d")


def add_days(day: str, days: int) -> str:
    return (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d")


@dataclass(frozen=True)
class LibraryQuery:
    """What is searched: a keyword (optionally one advertiser's ads) or one advertiser's page."""

    kind: str  # "keyword" or "page"
    term: str = ""
    page_id: str = ""
    advertiser_id: str = ""
    media_type: str = "all"
    sort_recent: bool = False
    # Pacific-time days (YYYY-MM-DD), max EXCLUSIVE; never min == max (the server drops both).
    start_date: tuple[str, str] | None = None
    platform: str = ""
    language: str = ""


def _encode(value: str) -> str:
    return quote(value, safe="-_.!~*'()")


def build_library_url(query: LibraryQuery) -> str:
    params = [("active_status", "active"), ("ad_type", "all"), ("country", "GE"),
              ("is_targeted_country", "false"), ("media_type", query.media_type)]
    if query.kind == "keyword":
        params += [("q", query.term), ("search_type", "keyword_unordered")]
    else:
        params += [("search_type", "page"), ("view_all_page_id", query.page_id)]
    if query.sort_recent:
        params += [("sort_data[mode]", "relevancy_monthly_grouped"),
                   ("sort_data[direction]", "desc")]
    if query.start_date:
        low, high = query.start_date
        if not _DAY.match(low) or not _DAY.match(high) or low >= high:
            raise ValueError(f"Bad Ad Library window {low}..{high}: max is exclusive and must be "
                             "after min.")
        params += [("start_date[min]", low), ("start_date[max]", high)]
    if query.platform:
        params.append(("publisher_platforms[0]", query.platform))
    if query.language:
        params.append(("content_languages[0]", query.language))
    if query.kind == "keyword" and query.advertiser_id:
        params.append(("page_ids[0]", query.advertiser_id))
    # Keys keep literal [] like the site's own links.
    return LIBRARY_URL + "?" + "&".join(f"{key}={_encode(value)}" for key, value in params)


# ─── The visitor session ────────────────────────────────────────────────────────────────────


def _wait(seconds: float) -> None:
    threading.Event().wait(seconds)


class LibrarySession:
    """One visitor session: the challenge cookie is kept and reused for every search of a scan,
    and the session paces and counts its requests so every caller shares one rhythm and one
    request budget. `pause` is how it waits (a scan passes one that stops at shutdown)."""

    def __init__(self, *, gap: tuple[float, float] = GAP_SECONDS,
                 pause: Callable[[float], None] = _wait,
                 client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(READ_SECONDS, connect=CONNECT_SECONDS),
            follow_redirects=False, trust_env=False)
        self._gap = gap
        self._pause = pause
        self._last = 0.0
        self.loads = 0

    def close(self) -> None:
        self._client.close()

    def _pace(self) -> None:
        if not self._last:
            return
        wait = self._last + random.uniform(*self._gap) - time.monotonic()  # nosec B311
        if wait > 0:
            self._pause(wait)

    def _send(self, method: str, url: str, headers: dict[str, str]) -> tuple[int, str]:
        deadline = time.monotonic() + TOTAL_SECONDS
        body = bytearray()
        try:
            with self._client.stream(method, url, headers=headers) as response:
                for chunk in response.iter_bytes():
                    body += chunk
                    if len(body) > MAX_BODY_BYTES:
                        raise AdLibraryError("http", "Ad Library answer is too large.")
                    if time.monotonic() > deadline:
                        raise AdLibraryError("timeout", "Ad Library answered too slowly.")
                status = response.status_code
        except httpx.TimeoutException as exc:
            raise AdLibraryError("timeout", "Ad Library did not answer in time.") from exc
        except httpx.HTTPError as exc:
            raise AdLibraryError("http",
                                 f"Ad Library request failed: {type(exc).__name__}.") from exc
        return status, body.decode("utf-8", errors="replace")

    def _solve(self, html: str, referer: str) -> bool:
        match = re.search(r"fetch\('(/__rd_verify_[^']+)'", html)
        if not match:
            return False
        self._send("POST", "https://www.facebook.com" + match.group(1),
                   {"user-agent": USER_AGENT, "origin": "https://www.facebook.com",
                    "referer": referer})
        return True

    def fetch_html(self, url: str) -> str:
        """GETs a library URL, answering the challenge page when Meta serves it. A refusal that
        survives the challenge ends the read: there is no second identity to try."""
        self._pace()
        self.loads += 1
        try:
            status, html = self._send("GET", url, NAV_HEADERS)
            if status == 403 and self._solve(html, url):
                status, html = self._send("GET", url, NAV_HEADERS)
        finally:
            self._last = time.monotonic()
        if status == 200:
            return html
        if status == 403:
            raise AdLibraryError("challenge", "Ad Library kept refusing after its challenge.")
        raise AdLibraryError("http", f"Ad Library answered HTTP {status}.")


# ─── Parsed shapes ──────────────────────────────────────────────────────────────────────────


@dataclass
class AdMedia:
    kind: str  # "image" or "video"
    url: str
    poster_url: str | None = None


@dataclass
class AdCard:
    title: str | None
    body: str | None
    link_description: str | None
    link_url: str | None
    caption: str | None


@dataclass
class AdFlags:
    is_aaa_eligible: bool | None = None
    state_media_label: str | None = None
    anti_scam_limited: bool | None = None
    total_active_time_sec: float | None = None
    extra_texts: list[str] = field(default_factory=list)
    extra_links: list[str] = field(default_factory=list)


@dataclass
class LibraryAd:
    ad_archive_id: str
    page_id: str
    page_name: str
    profile_url: str | None
    picture_url: str | None
    like_count: float | None
    page_categories: list[str]
    collation_id: str | None
    collation_count: float | None
    is_active: bool
    start_date: datetime
    last_delivery_date: datetime | None
    platforms: list[str]
    display_format: str | None
    cta_type: str | None
    cta_text: str | None
    title: str | None
    body: str | None
    link_url: str | None
    link_description: str | None
    landing_domain: str | None
    cards: list[AdCard]
    flags: AdFlags
    media: list[AdMedia]
    raw: Any


@dataclass
class EchoCheck:
    foreign: bool = False
    dropped: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


@dataclass
class LibraryResult:
    total: int | None  # every ad matching the search, including ones past this page
    has_more: bool  # page_info.has_next_page: False means this page listed everything
    ads: list[LibraryAd]
    last_group_start: datetime | None  # a walk's cursor
    dropped: int  # raw results that failed to parse: a layout-drift signal
    echo: dict | None
    echo_mismatch: bool
    echo_check: EchoCheck


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _number(value: Any) -> float | None:
    return value if isinstance(value, int | float) and not isinstance(value, bool) else None


def _flag(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _strings(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _dicts(value: Any) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


_PLACEHOLDER = re.compile(r"\{\{[^}]+\}\}")


def _clean(text: Any) -> str | None:
    """Trimmed text, or None for nothing or a {{product.name}} template."""
    value = text.strip() if isinstance(text, str) else ""
    return value if value and not _PLACEHOLDER.search(value) else None


def _from_unix(seconds: Any) -> datetime | None:
    number = _number(seconds)
    return datetime.fromtimestamp(number, UTC) if number else None


_HOST = re.compile(r"^[^\s./:@]+(\.[^\s./:@]+)+$")


def domain_of(text: str | None) -> str | None:
    """"https://www.Shop.ge/x" or "shop.ge" gives "shop.ge"; anything else gives None."""
    lowered = (text or "").strip().lower()
    if not lowered:
        return None
    host = re.split(r"[/?#\s]", re.sub(r"^[a-z][a-z0-9+.-]*://", "", lowered), maxsplit=1)[0]
    host = re.sub(r"^www\.", "", host)
    return host if _HOST.match(host) else None


# ─── Parsing ────────────────────────────────────────────────────────────────────────────────

_DECODER = json.JSONDecoder()


def _find_connection(value: Any) -> Any:
    if isinstance(value, dict):
        if "search_results_connection" in value:
            return value["search_results_connection"]
        children = value.values()
    elif isinstance(value, list):
        children = value
    else:
        return None
    for child in children:
        found = _find_connection(child)
        if found is not None:
            return found
    return None


def _json_after(text: str, marker: str, start: int) -> Any:
    at = text.find(marker, start)
    if at < 0:
        return None
    index = at + len(marker)
    while index < len(text) and text[index] not in "{[":
        index += 1
    if index >= len(text):
        return None
    try:
        return _DECODER.raw_decode(text, index)[0]
    except ValueError:
        return None


def read_echo(html: str) -> dict | None:
    """What the server parsed out of the URL: the server-rendered preloader's query variables."""
    at = html.find('"preloaderID":"adp_AdLibraryFoundationRootQueryRelayPreloader_')
    if at < 0:
        return None
    variables = _json_after(html, '"variables":', at)
    return variables if isinstance(variables, dict) else None


def _norm(text: str) -> str:
    import unicodedata
    return " ".join(unicodedata.normalize("NFC", text).strip().lower().split())


def check_echo(query: LibraryQuery, echo: dict | None) -> EchoCheck:
    """Compares the server's echo with the query: a wrong base field means the page answers
    another search (foreign); a missing or dropped filter means this page is incomplete."""
    if echo is None:
        return EchoCheck(False, ["echo"], ["the page did not echo its filters"])
    check = EchoCheck()

    def base(name: str, actual: Any, expected: str, same: Callable[[str], bool] | None = None):
        if not isinstance(actual, str):
            if "echo" not in check.dropped:
                check.dropped.append("echo")
            check.problems.append(f"no {name} in the echo")
        elif not (same(actual) if same else actual == expected):
            check.foreign = True
            check.problems.append(f'{name} is "{actual}", not "{expected}"')

    def filter_ok(ok: bool, name: str, message: str):
        if ok:
            return
        if name not in check.dropped:
            check.dropped.append(name)
        check.problems.append(message)

    if echo.get("activeStatus") and echo["activeStatus"] != "active":
        base("status", echo["activeStatus"], "active")
    if echo.get("country") and echo["country"] != "GE":
        base("country", echo["country"], "GE")
    if query.kind == "keyword":
        base("search type", echo.get("searchType"), "keyword_unordered")
        base("query", echo.get("queryString"), query.term,
             lambda actual: _norm(actual) == _norm(query.term))
    else:
        base("search type", echo.get("searchType"), "page")
        base("advertiser page", echo.get("viewAllPageID"), query.page_id)
    media = echo.get("mediaType") or "all"
    filter_ok(media == query.media_type, "mediaType",
              f"media type {media} instead of {query.media_type}")
    window = echo.get("startDate") if isinstance(echo.get("startDate"), dict) else {}
    if query.start_date:
        low, high = query.start_date
        filter_ok(window.get("min") == low and window.get("max") == high, "startDate",
                  f"date window {window.get('min')}..{window.get('max')} instead of {low}..{high}")
    else:
        filter_ok(not window.get("min") and not window.get("max"), "startDate",
                  f"an unrequested date window {window.get('min')}..{window.get('max')}")
    if query.sort_recent:
        sort = echo.get("sortData") if isinstance(echo.get("sortData"), dict) else {}
        filter_ok(sort.get("mode") == "SORT_BY_RELEVANCY_MONTHLY_GROUPED"
                  and sort.get("direction") == "DESCENDING", "sort",
                  "sort is not most recent")
    if query.platform:
        filter_ok(any(str(item).lower() == query.platform
                      for item in echo.get("publisherPlatforms") or []), "platform",
                  f"platform filter {query.platform} dropped")
    if query.language:
        filter_ok(any(str(item).lower() == query.language.lower()
                      for item in echo.get("contentLanguages") or []), "language",
                  f"language filter {query.language} dropped")
    if query.kind == "keyword" and query.advertiser_id:
        filter_ok(query.advertiser_id in (echo.get("pageIDs") or []), "advertiser",
                  f"advertiser filter {query.advertiser_id} dropped")
    return check


def _normalize_ad(ad: dict, raw: Any) -> LibraryAd:
    snapshot = ad["snapshot"]
    cards = _dicts(snapshot.get("cards"))
    first_card = cards[0] if cards else {}
    media: list[AdMedia] = []
    for video in _dicts(snapshot.get("videos")):
        url = _text(video.get("video_sd_url")) or _text(video.get("video_hd_url"))
        if url:
            media.append(AdMedia("video", url, _text(video.get("video_preview_image_url"))))
    for image in _dicts(snapshot.get("images")):
        url = _text(image.get("resized_image_url")) or _text(image.get("original_image_url"))
        if url:
            media.append(AdMedia("image", url))
    for card in cards:
        video = _text(card.get("video_sd_url")) or _text(card.get("video_hd_url"))
        if video:
            media.append(AdMedia("video", video, _text(card.get("video_preview_image_url"))))
        else:
            image = _text(card.get("resized_image_url")) or _text(card.get("original_image_url"))
            if image:
                media.append(AdMedia("image", image))
    ad_cards = [AdCard(_clean(card.get("title")), _clean(card.get("body")),
                       _clean(card.get("link_description")), _text(card.get("link_url")),
                       _clean(card.get("caption"))) for card in cards]
    ad_cards = [card for card in ad_cards if card.title or card.body or card.link_description
                or card.link_url or card.caption]
    body = snapshot.get("body")
    regional = ad.get("regional_regulation_data")
    anti_scam = regional.get("tw_anti_scam") if isinstance(regional, dict) else None
    return LibraryAd(
        ad_archive_id=ad["ad_archive_id"], page_id=ad["page_id"],
        page_name=_text(snapshot.get("page_name")) or _text(ad.get("page_name")) or ad["page_id"],
        profile_url=_text(snapshot.get("page_profile_uri")),
        picture_url=_text(snapshot.get("page_profile_picture_url")),
        like_count=_number(snapshot.get("page_like_count")),
        page_categories=_strings(snapshot.get("page_categories")),
        collation_id=_text(ad.get("collation_id")),
        collation_count=_number(ad.get("collation_count")),
        is_active=_flag(ad.get("is_active")) is not False,
        start_date=_from_unix(ad.get("start_date")) or datetime.now(UTC),
        last_delivery_date=_from_unix(ad.get("end_date")),
        platforms=_strings(ad.get("publisher_platform")),
        display_format=_text(snapshot.get("display_format")),
        cta_type=_text(snapshot.get("cta_type")) or _text(first_card.get("cta_type")),
        cta_text=_text(snapshot.get("cta_text")) or _text(first_card.get("cta_text")),
        title=_clean(snapshot.get("title")) or _clean(first_card.get("title")),
        body=_clean(body.get("text") if isinstance(body, dict) else None)
        or _clean(first_card.get("body")),
        link_url=_text(snapshot.get("link_url")) or _text(first_card.get("link_url")),
        link_description=_clean(snapshot.get("link_description"))
        or _clean(first_card.get("link_description")),
        landing_domain=domain_of(_text(snapshot.get("caption")))
        or domain_of(_text(first_card.get("caption"))),
        cards=ad_cards,
        flags=AdFlags(
            is_aaa_eligible=_flag(ad.get("is_aaa_eligible")),
            state_media_label=_clean(ad.get("state_media_run_label")),
            anti_scam_limited=_flag(anti_scam.get("is_limited_delivery"))
            if isinstance(anti_scam, dict) else None,
            total_active_time_sec=_number(ad.get("total_active_time")),
            extra_texts=[text for text in (_clean(item.get("text"))
                                           for item in _dicts(snapshot.get("extra_texts")))
                         if text],
            extra_links=[link for link in _strings(snapshot.get("extra_links")) if link.strip()]),
        media=media[:10], raw=raw)


def _raw_start(item: Any) -> datetime | None:
    start = item.get("start_date") if isinstance(item, dict) else None
    return datetime.fromtimestamp(start, UTC) if _number(start) and start > 0 else None


def _valid_ad(item: Any) -> bool:
    return (isinstance(item, dict) and isinstance(item.get("ad_archive_id"), str)
            and isinstance(item.get("page_id"), str) and isinstance(item.get("snapshot"), dict))


_SCRIPT = re.compile(r'<script type="application/json"[^>]*>(.*?)</script>', re.S)


def parse_library_html(html: str, query: LibraryQuery | None = None) -> LibraryResult:
    """Extracts the embedded first page of results from the library HTML. With `query`, also
    checks the server's echo of the filters against it."""
    if '"xfb_ad_library_is_captcha_required":true' in html:
        raise AdLibraryError("captcha", "Ad Library is asking for a captcha.")
    for block in _SCRIPT.findall(html):
        if "search_results_connection" not in block:
            continue
        try:
            connection = _find_connection(json.loads(block))
        except ValueError:
            continue
        if not isinstance(connection, dict) or not isinstance(connection.get("edges"), list):
            continue
        edges = [edge["node"]["collated_results"] for edge in connection["edges"]
                 if isinstance(edge, dict) and isinstance(edge.get("node"), dict)
                 and isinstance(edge["node"].get("collated_results"), list)]
        if len(edges) != len(connection["edges"]):
            continue
        ads: list[LibraryAd] = []
        dropped = 0
        for group in edges:
            for item in group:
                if _valid_ad(item):
                    ads.append(_normalize_ad(item, item))
                else:
                    dropped += 1
        total = connection.get("count") if _number(connection.get("count")) is not None else None
        page_info = connection.get("page_info")
        has_next = page_info.get("has_next_page") if isinstance(page_info, dict) else None
        echo = read_echo(html)
        echo_check = check_echo(query, echo) if query else EchoCheck()
        return LibraryResult(
            total=int(total) if total is not None else None,
            # Without page_info, only count arithmetic can say the page held everything.
            has_more=has_next if isinstance(has_next, bool)
            else (total is None or total > len(ads)),
            ads=ads, last_group_start=_raw_start(edges[-1][0]) if edges and edges[-1] else None,
            dropped=dropped, echo=echo,
            echo_mismatch=echo_check.foreign or bool(echo_check.dropped), echo_check=echo_check)
    # A page with no results still embeds an (empty) connection, so reaching here means the layout
    # changed (or one of the occasional result-less shells: search_ad_library asks once more).
    title = re.search(r"<title[^>]*>([^<]{0,80})", html)
    raise AdLibraryError(
        "layout", f"Ad Library page no longer embeds search results ({len(html)} bytes"
        f"{', ' + repr(title.group(1).strip()) if title else ''}); the collector needs updating.")


def search_ad_library(query: LibraryQuery, session: LibrarySession) -> LibraryResult:
    """One Ad Library search (its first 30 results), read with the scan's session."""
    url = build_library_url(query)
    try:
        return parse_library_html(session.fetch_html(url), query)
    except AdLibraryError as exc:
        # Meta now and then answers 200 with a shell that has no results in it; the same URL is
        # fine a few seconds later. A real layout change fails twice. The retry is a real
        # request: the session counts and paces it.
        if exc.kind != "layout":
            raise
    return parse_library_html(session.fetch_html(url), query)
