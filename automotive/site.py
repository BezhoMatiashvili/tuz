"""Wires the garage site into the automotive application.

``automotive.api.create_app`` calls ``install_site`` once. Everything public or staff-facing
that the site adds is registered here, and the guard is added last so it runs first.
"""

from __future__ import annotations

import contextlib
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse

from automotive import channels
from automotive.live_store import LiveStore
from automotive.live_web import LiveRecorder
from automotive.media_reader import MediaReader
from automotive.meta_db import MetaDatabase
from automotive.offers import OfferStore
from automotive.prompt_library import PromptStore
from automotive.rules import Rules
from automotive.site_admin import build_admin_router
from automotive.site_auth import SiteAuth, build_auth_router
from automotive.site_catalog import Catalog, CatalogStore, build_catalog_router
from automotive.site_chat import build_chat_router, build_public_chat
from automotive.site_content import SiteContent
from automotive.site_guard import DailyBudget, SiteGuard
from automotive.site_live import build_live_router
from automotive.site_meta_activity import build_meta_activity_router
from automotive.site_meta_admin import build_meta_admin_router
from automotive.site_pages import MediaCache, Pages, build_pages_router
from automotive.site_repository import SiteDatabaseNotConfigured, SiteRepository
from automotive.site_seo import PartsPages, build_seo_router
from automotive.site_versions import build_versions_router

LOGGER = logging.getLogger(__name__)
LOOPBACK = {"localhost", "127.0.0.1", "::1"}


@dataclass
class SiteContext:
    repository: Any
    auth: SiteAuth
    content: SiteContent
    catalog_store: CatalogStore
    chat: Any
    pages: Pages
    offers: OfferStore


def check_serving(settings: Any) -> None:
    """Refuse to start in a shape that would publish the unauthenticated staff API, or
    put every visitor behind one rate limit."""
    public = [host for host in getattr(settings, "allowed_hosts", ()) if host not in LOOPBACK]
    if public and not getattr(settings, "staff_auth", False):
        raise ValueError(
            "The staff login cannot be switched off while a public host is allowed. "
            "Remove AUTOMOTIVE_STAFF_AUTH=false or the public origins.")
    if public and not getattr(settings, "trusted_proxies", ()):
        raise ValueError(
            "A public host needs AUTOMOTIVE_TRUSTED_PROXIES: without the proxy's address "
            "every visitor shares one rate limit.")
    if public and (getattr(settings, "chat_engine", "") or "assistant") != "assistant":
        raise ValueError(
            "A public host needs AUTOMOTIVE_CHAT_ENGINE=assistant: only that engine keeps a "
            "visitor's chat away from the staff tools.")


def _paced(limit: Any) -> DailyBudget:
    """A day's allowance of which no clock hour may spend more than a quarter (rounded up,
    and never under ten), so one burst of abuse costs that hour's visitors, not the whole
    day's. A quarter, not less: two addresses at the chat's per-address day (an eighth) must
    not be able to fill an hour on their own."""
    limit = max(0, int(limit))
    return DailyBudget(limit, per_hour=max(10, -(-limit // 4)))


def _shop_phone(content: SiteContent) -> str:
    """The shop's phone from the site's own content ('' when there is none yet)."""
    try:
        phone = content.snapshot()["sections"]["brand"].get("phone")
    except Exception:
        return ""
    return " ".join(phone.split()) if isinstance(phone, str) else ""


def _live_store(settings: Any) -> LiveStore | None:
    """The Live chats store on the site's own login (``garage_site``), or None while that login
    is not configured: the page then says so and nothing is recorded."""
    url = str(getattr(settings, "site_database_url", "") or "")
    return LiveStore(MetaDatabase(url, application_name="garage-site-live")) if url else None


def _prompt_store(settings: Any) -> PromptStore | None:
    """The prompt edits on the site's own login (``garage_site``), or None while that login
    is not configured: the bot then sends the packaged prompts."""
    url = str(getattr(settings, "site_database_url", "") or "")
    return PromptStore(MetaDatabase(url, application_name="garage-site-prompts")) if url else None


def install_site(app: FastAPI, settings: Any, *, repository: Any, vin_service: Any,
                 chat_service: Any, search_service: Any = None,
                 site: dict | None = None) -> SiteContext:
    """Register the site's routes and middleware. ``site`` carries test doubles:
    ``repository`` (SiteRepository-like), ``catalog`` (a Catalog), ``public_search``,
    ``buckets``, ``live`` (``{"store": ...}``: the Live chats store, None for none),
    ``prompts`` (a ``prompt_library.PromptStore``, None for none) and ``versions``
    (``{"store": ...}``: a ``site_versions.VersionsStore`` over a throwaway state folder).
    ``search_service`` is the staff coordinator and is deliberately not reused for visitors."""
    overrides = site or {}
    origins = tuple(getattr(settings, "public_origins", ()) or ())
    site_repository = overrides.get("repository") or SiteRepository(
        getattr(settings, "site_database_url", ""))
    auth = SiteAuth(site_repository,
                    secure_cookies=any(origin.startswith("https://") for origin in origins))
    content = SiteContent(site_repository)
    offer_store = OfferStore(site_repository)  # discounts and bundles, as customers see them
    # The owner's prompt edits (dashboard > Prompts), on the site's own login. The chat service
    # carries them, so the staff chat and the public widget send the edited texts.
    prompts = overrides["prompts"] if "prompts" in overrides else _prompt_store(settings)
    if prompts is not None and getattr(chat_service, "prompt_texts", None) is None:
        with contextlib.suppress(AttributeError):
            chat_service.prompt_texts = prompts
    live_overrides = overrides.get("live", {})
    live_store = live_overrides["store"] if "store" in live_overrides else _live_store(settings)
    rules = getattr(chat_service, "rules", None)
    catalog_store = CatalogStore(getattr(settings, "database_url", ""),
                                 rules if isinstance(rules, Rules) else None)
    if isinstance(overrides.get("catalog"), Catalog):
        catalog_store.replace(overrides["catalog"])

    chat = None
    key = str(getattr(settings, "vin_hmac_key", "") or "")
    if "public_search" in overrides or (getattr(settings, "anthropic_api_key", "")
                                        and len(key.encode()) >= 32):
        recorder = None
        if live_store is not None:
            # Staff read the visitors' chat on the Live chats page (kept for good; its alarms
            # for the website chat log's days, 30 by default) and may switch the assistant off
            # for one visitor.
            recorder = LiveRecorder(
                live_store,
                retention_days=int(getattr(settings, "site_chat_log_retention_days", 30) or 30),
                shop_phone=lambda: _shop_phone(content),
                prune=channels.channel() == channels.EVERYONE)
        try:
            chat = build_public_chat(
                settings, chat_service, repository, vin_service, catalog_store,
                _paced(getattr(settings, "site_chat_daily_turns", 300)),
                overrides.get("public_search"), live=recorder)
            openrouter = str(getattr(settings, "openrouter_api_key", "") or "")
            chat.reader = overrides.get("media_reader") or (
                MediaReader(openrouter) if openrouter else None)
        except Exception:  # The site still serves pages and search without the assistant.
            LOGGER.warning("site_chat_unavailable")
            if recorder is not None:
                recorder.close()

    pages = Pages(content=content, catalog_store=catalog_store,
                  chat_available=lambda: chat is not None,
                  public_origin=origins[0] if origins else "",
                  media_available=lambda: chat is not None and chat.reader is not None)
    media = MediaCache(site_repository)

    @asynccontextmanager
    async def lifespan(_: Any):
        catalog_store.start()
        yield
        catalog_store.stop()
        if chat is not None:
            chat.close()

    # An empty router whose only job is to carry the lifespan into the application.
    app.include_router(APIRouter(lifespan=lifespan))
    parts_pages = PartsPages(pages)
    pages.landing_links, pages.sitemap_xml = parts_pages.landing_links, parts_pages.sitemap
    app.include_router(build_pages_router(pages, media))
    app.include_router(build_seo_router(parts_pages))
    app.include_router(build_catalog_router(
        catalog_store, vin_service,
        _paced(getattr(settings, "site_vin_daily_decodes", 200))))
    app.include_router(build_chat_router(
        chat, lambda: bool(content.snapshot()["sections"]["chat"].get("enabled")),
        lambda: bool(content.snapshot()["sections"]["chat"].get("media_site"))))
    app.include_router(build_auth_router(auth))
    app.include_router(build_admin_router(
        auth=auth, repository=site_repository, content=content, catalog_store=catalog_store,
        settings=settings, media_cache=media, prompts=prompts, inventory_repository=repository,
        offer_store=offer_store))
    app.include_router(build_meta_admin_router(settings, **overrides.get("meta", {})))
    app.include_router(build_meta_activity_router(settings, **overrides.get("meta_activity", {})))
    app.include_router(build_versions_router(auth, site_repository, settings,
                                             **overrides.get("versions", {})))
    app.include_router(build_live_router(live_store))

    @app.get("/api/v1/operator/release", include_in_schema=False)
    def release() -> dict:
        """What this process runs, for the server's release checks (site_guard lets only a
        direct loopback caller reach it)."""
        return {"release": channels.release_sha(), "channel": channels.channel(),
                "protocol": channels.PROTOCOL, "catalog_loaded": catalog_store.loaded}

    @app.exception_handler(SiteDatabaseNotConfigured)
    async def site_database_missing(request: Request,
                                    exc: SiteDatabaseNotConfigured) -> JSONResponse:
        return JSONResponse({"detail": {"code": "SITE_NOT_CONFIGURED"}}, status_code=503)

    # Added last, so it is the outermost middleware and runs before ``protections``.
    app.add_middleware(SiteGuard, auth=auth, settings=settings,
                       buckets=overrides.get("buckets"))
    context = SiteContext(site_repository, auth, content, catalog_store, chat, pages,
                          offer_store)
    app.state.site = context
    return context
