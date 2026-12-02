"""Versions page API: which release each channel runs, and the request to change it.

``site.install_site`` mounts this router under ``/api/admin``. The site guard has already
required a staff session, an allow-listed Origin and the CSRF header for every route; each route
here then requires the admin role before it reads a body, checks a password or opens a file.

The site changes nothing on the server and starts no process. The server's release helper
(``ops/digitalocean/server/tuz_release.py``, running as root) writes ``catalog.json``,
``status.json`` and ``history.json`` into the state folder (``AUTOMOTIVE_RELEASE_DIR``). This
module only reads them, with a size cap, and hands on the fields it knows, capped, so a damaged
or odd file can neither break the page nor put text of its own on it. A switch is one small file
in ``requests/``, written atomically; the helper picks it up, checks everything again itself and
deletes it. No database is involved, except the audit row written before the file.

While the folder or the catalog is missing (a laptop, the browser fixtures) every route answers
503 VERSIONS_NOT_CONFIGURED; the rest of the site is unaffected.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import secrets
import stat
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from automotive import channels
from automotive.site_admin import _address, _admin, _fail
from automotive.site_auth import PASSWORD_MAX, USERNAME, AuthError, ip_key

LOGGER = logging.getLogger(__name__)

CHANNELS = (channels.EVERYONE, channels.TESTERS)
# Refusals and failures, shared with the helper (and the dashboard's strings).
CODES = ("NOT_ON_MAIN", "CI_FAILED", "CI_PENDING", "CI_UNKNOWN", "NO_VERSIONS_FEATURE",
         "NO_TESTERS_FEATURE", "NEEDS_MIGRATION", "PROTOCOL_MISMATCH", "ALREADY_RUNNING",
         "NOT_INSTALLED", "COOLDOWN", "BAD_REQUEST", "MIRROR_UNAVAILABLE", "BUILD_FAILED",
         "PREFLIGHT_FAILED", "HEALTH_FAILED", "INTERRUPTED", "BUSY")
CI_STATES = ("success", "failure", "pending", "none", "unknown")
RUNNING = ("queued", "checking", "building", "preflight", "switching", "verifying")
STATES = (*RUNNING, "done", "failed", "rolled_back", "failed_rollback")
SWITCH_FIELDS = ("channel", "sha", "password")

MAX_FILE = 256 * 1024
MAX_COMMITS = 60
MAX_BRANCHES = 12
MAX_HISTORY = 30  # entries read
HISTORY_SHOWN = 15  # newest entries returned
# The catalog is rebuilt every few minutes; an older one may describe commits that moved on.
STALE_SECONDS = 8 * 60
# A switch that reported progress this recently is still taken to be running.
BUSY_SECONDS = 30 * 60

COMMIT = re.compile(r"[0-9a-f]{40}")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class VersionsUnavailable(Exception):
    """The state folder, the catalog or the requests folder cannot be used. ``code`` says
    which, for the log only; the API answers 503 VERSIONS_NOT_CONFIGURED either way."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class SwitchRefused(Exception):
    """A switch the catalog does not allow; ``status``, ``code`` and ``fields`` are the answer."""

    def __init__(self, status: int, code: str, fields: dict | None = None) -> None:
        super().__init__(code)
        self.status, self.code, self.fields = status, code, fields


# -- what the helper wrote, reduced to what is shown ---------------------------------------------

def _text(value: Any, limit: int) -> str:
    """A short single-line string; anything else is ''."""
    return CONTROL.sub(" ", value).strip()[:limit] if isinstance(value, str) else ""


def _moment(text: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _when(value: Any) -> str | None:
    """A timestamp as written when it is one, else None."""
    text = _text(value, 40)
    return text if _moment(text) is not None else None


def _sha(value: Any) -> str:
    return value if isinstance(value, str) and COMMIT.fullmatch(value) else ""


def _items(value: Any, limit: int) -> list[dict]:
    return [item for item in value[:limit] if isinstance(item, dict)] if isinstance(
        value, list) else []


def _refusal(can: Any, channel: str) -> str | None:
    """Why a commit cannot go to a channel; None only when the helper said so in as many words.
    Anything missing or unknown counts as a refusal."""
    if not isinstance(can, dict) or channel not in can:
        return "BAD_REQUEST"
    value = can[channel]
    if value is None:
        return None
    return value if isinstance(value, str) and value in CODES else "BAD_REQUEST"


def clean_channel(raw: Any) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    workers = raw.get("workers")
    return {"installed": raw.get("installed") is True, "sha": _sha(raw.get("sha")),
            "since": _when(raw.get("since")),
            "workers": {"running": isinstance(workers, dict) and workers.get("running") is True}}


def clean_commit(raw: dict) -> dict | None:
    sha = _sha(raw.get("sha"))
    if not sha:
        return None
    branches = raw.get("branches")
    ran_on = raw.get("ran_on")
    ci = raw.get("ci")
    return {
        "sha": sha, "short": _text(raw.get("short"), 12) or sha[:7],
        "date": _when(raw.get("date")) or "", "subject": _text(raw.get("subject"), 120),
        "branches": [name for name in (_text(item, 200) for item in branches[:MAX_BRANCHES])
                     if name] if isinstance(branches, list) else [],
        "main_line": raw.get("main_line") is True,
        "ci": ci if isinstance(ci, str) and ci in CI_STATES else "unknown",
        "on_server": raw.get("on_server") is True,
        "ran_on": [name for name in CHANNELS if isinstance(ran_on, list) and name in ran_on],
        "can": {name: _refusal(raw.get("can"), name) for name in CHANNELS}}


def clean_catalog(raw: dict) -> dict:
    mirror = raw.get("mirror") if isinstance(raw.get("mirror"), dict) else {}
    known = raw.get("channels") if isinstance(raw.get("channels"), dict) else {}
    commits = (clean_commit(item) for item in _items(raw.get("commits"), MAX_COMMITS))
    return {"generated_at": _when(raw.get("generated_at")),
            "mirror": {"ok": mirror.get("ok") is True,
                       "fetched_at": _when(mirror.get("fetched_at"))},
            "channels": {name: clean_channel(known.get(name)) for name in CHANNELS},
            "commits": [commit for commit in commits if commit]}


def clean_status(raw: Any) -> dict | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("state"), str) \
            or raw["state"] not in STATES:
        return None
    channel, code = raw.get("channel"), raw.get("code")
    return {"id": _text(raw.get("id"), 32), "state": raw["state"],
            "channel": channel if isinstance(channel, str) and channel in CHANNELS else "",
            "from": _sha(raw.get("from")), "to": _sha(raw.get("to")),
            "requested_by": _text(raw.get("requested_by"), 32),
            "requested_at": _when(raw.get("requested_at")),
            "updated_at": _when(raw.get("updated_at")),
            "finished_at": _when(raw.get("finished_at")),
            "code": code if isinstance(code, str) and code in CODES else None,
            "detail": _text(raw.get("detail"), 300)}


def clean_history(raw: Any) -> list[dict]:
    if isinstance(raw, dict):
        raw = raw.get("history")
    # The helper appends, so the newest entries are the last ones; the page wants them first.
    entries = [{"at": _when(item.get("at")) or "",
                "channel": item["channel"] if isinstance(item.get("channel"), str)
                and item["channel"] in CHANNELS else "",
                "from": _sha(item.get("from")), "to": _sha(item.get("to")),
                "by": _text(item.get("by"), 40), "result": _text(item.get("result"), 40)}
               for item in (raw[-MAX_HISTORY:] if isinstance(raw, list) else [])
               if isinstance(item, dict)]
    return sorted(entries, key=lambda entry: entry["at"], reverse=True)[:HISTORY_SHOWN]


# -- the state folder ---------------------------------------------------------------------------

class VersionsStore:
    """Reads the helper's files and writes switch requests. ``clock`` is time.time."""

    def __init__(self, directory: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.directory, self.clock = directory, clock
        # One request at a time: the site is a single process, so this is what makes
        # "no request waiting, none running, then write" one step.
        self._lock = threading.Lock()

    def _read(self, name: str) -> Any:
        """A JSON file of at most MAX_FILE bytes. OSError or ValueError when it cannot be used."""
        descriptor = os.open(self.directory / name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError("not a regular file")
            data = handle.read(MAX_FILE + 1)
        if len(data) > MAX_FILE:
            raise ValueError("file too large")
        try:
            return json.loads(data)
        except RecursionError:
            raise ValueError("too deeply nested") from None

    def _catalog(self) -> dict:
        if not self.directory.is_dir():
            raise VersionsUnavailable("NO_DIRECTORY")
        try:
            raw = self._read("catalog.json")
        except FileNotFoundError:
            raise VersionsUnavailable("NO_CATALOG") from None
        except (OSError, ValueError):
            raise VersionsUnavailable("BAD_CATALOG") from None
        if not isinstance(raw, dict):
            raise VersionsUnavailable("BAD_CATALOG")
        return clean_catalog(raw)

    def _optional(self, name: str) -> Any:
        """status.json and history.json: a missing or damaged one is just nothing to show."""
        try:
            return self._read(name)
        except (OSError, ValueError):
            return None

    def _stale(self, catalog: dict) -> bool:
        moment = _moment(catalog["generated_at"] or "")
        return moment is None or self.clock() - moment.timestamp() > STALE_SECONDS

    def snapshot(self, site_release: str) -> dict:
        """Everything the Versions page shows. VersionsUnavailable without a usable catalog."""
        catalog = self._catalog()
        return {"site": {"release": site_release, "channel": channels.channel()},
                "generated_at": catalog["generated_at"], "stale": self._stale(catalog),
                "mirror": catalog["mirror"], "channels": catalog["channels"],
                "commits": catalog["commits"],
                "status": clean_status(self._optional("status.json")),
                "history": clean_history(self._optional("history.json"))}

    def _busy(self, requests: Path) -> bool:
        """A request waiting for the helper, or a switch that reported progress lately."""
        try:
            if any(name.endswith(".json") and not name.startswith(".")
                   for name in os.listdir(requests)):
                return True
        except OSError:
            raise VersionsUnavailable("NO_REQUESTS") from None
        status = clean_status(self._optional("status.json"))
        if status is None or status["state"] not in RUNNING:
            return False
        updated = _moment(status["updated_at"] or "")
        return updated is not None and self.clock() - updated.timestamp() < BUSY_SECONDS

    def request_switch(self, *, channel: str, sha: str, username: str,
                       audit: Callable[[dict], None] | None = None) -> str:
        """Ask the helper to put ``sha`` on ``channel``; the request's id.

        The catalog decides: SwitchRefused for a stale catalog (503), an unknown commit (404),
        one the channel may not have (422, the reason in fields) or a switch already waiting or
        running (409). ``audit`` is called with the change (channel, from, to) once all of that
        passes and before anything is written; whatever it raises stops the request."""
        if channel not in CHANNELS:
            raise SwitchRefused(422, "INVALID_FIELDS", {"channel": "INVALID"})
        if not USERNAME.fullmatch(username):  # the helper refuses any other name
            raise SwitchRefused(422, "BAD_REQUEST")
        with self._lock:
            catalog = self._catalog()
            if self._stale(catalog):
                raise SwitchRefused(503, "VERSIONS_STALE")
            commit = next((item for item in catalog["commits"] if item["sha"] == sha), None)
            if commit is None:
                raise SwitchRefused(404, "NOT_FOUND")
            if commit["can"][channel]:
                raise SwitchRefused(422, "NOT_ELIGIBLE", {"reason": commit["can"][channel]})
            requests = self.directory / "requests"
            try:
                requests.mkdir(mode=0o700, exist_ok=True)
            except OSError:
                raise VersionsUnavailable("NO_REQUESTS") from None
            if self._busy(requests):
                raise SwitchRefused(409, "SWITCH_BUSY")
            if audit is not None:
                audit({"channel": channel, "from": catalog["channels"][channel]["sha"],
                       "to": sha})
            return self._write(requests, channel, sha, username)

    def _write(self, requests: Path, channel: str, sha: str, username: str) -> str:
        """The request as a file the helper never sees half written: a hidden temporary name
        in the same folder, then one rename."""
        request_id = secrets.token_hex(16)
        body = {"id": request_id, "channel": channel, "sha": sha, "requested_by": username,
                "requested_at": datetime.fromtimestamp(self.clock(), UTC).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")}
        temporary = requests / f".{request_id}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            with os.fdopen(os.open(temporary, flags, 0o600), "w", encoding="utf-8") as handle:
                json.dump(body, handle)
            os.replace(temporary, requests / f"{request_id}.json")
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise VersionsUnavailable("NO_REQUESTS") from None
        return request_id


# -- routes -------------------------------------------------------------------------------------

async def _json_object(request: Request) -> dict[str, Any]:
    """The JSON object a route reads. Parsed here, so no error ever repeats what was sent."""
    try:
        data = json.loads(await request.body())
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise _fail(422, "INVALID_FIELDS")
    return data


Payload = Annotated[dict[str, Any], Depends(_json_object)]
AdminUser = Annotated[dict, Depends(_admin)]


def _switch_fields(payload: dict) -> tuple[str, str, str]:
    """channel, sha and password, or 422 INVALID_FIELDS with a code per field, never a value."""
    channel, sha, password = (payload.get(key) for key in SWITCH_FIELDS)
    valid = {
        "channel": isinstance(channel, str) and channel in CHANNELS,
        "sha": isinstance(sha, str) and COMMIT.fullmatch(sha) is not None,
        "password": isinstance(password, str) and 0 < len(password) <= 4 * PASSWORD_MAX}
    errors = {key[:60]: "UNKNOWN" for key in payload if key not in SWITCH_FIELDS}
    errors.update({key: "INVALID" if key in payload else "REQUIRED"
                   for key, ok in valid.items() if not ok})
    if errors:
        raise _fail(422, "INVALID_FIELDS", errors)
    return channel, sha, password


def build_versions_router(auth: Any, repository: Any, settings: Any, *,
                          store: VersionsStore | None = None) -> APIRouter:
    """The /api/admin/versions routes, admin only. ``store`` replaces the real one in tests;
    by default it reads ``settings.release_state_dir``. Never raises: a missing folder
    only makes the routes answer 503."""
    router = APIRouter(prefix="/api/admin", include_in_schema=False)
    if store is None:
        store = VersionsStore(Path(settings.release_state_dir))

    @router.get("/versions")
    def versions(_: AdminUser) -> dict:
        try:
            return store.snapshot(channels.release_sha())
        except VersionsUnavailable as error:
            LOGGER.debug("versions_unavailable %s", error.code)
            raise _fail(503, "VERSIONS_NOT_CONFIGURED") from None

    @router.post("/versions/switch", status_code=202)
    def switch(request: Request, user: AdminUser, payload: Payload) -> dict:
        """Put a commit on a channel: the password again, then the catalog's say, then the audit
        row, and only then the request file for the helper. 202 with the request's id."""
        channel, sha, password = _switch_fields(payload)
        try:
            auth.confirm_password(user, password,
                                  ip_key(request.client.host if request.client else None))
        except AuthError as error:
            raise _fail(error.status, error.code) from None

        def audit(detail: dict) -> None:
            try:
                repository.audit(user, "release.switch_requested", sha[:12], detail,
                                 _address(request))
            except Exception as error:  # no row, no request; the type is all that is logged
                LOGGER.warning("versions_audit_failed %s", type(error).__name__)
                raise _fail(503, "AUDIT_UNAVAILABLE") from None

        try:
            request_id = store.request_switch(channel=channel, sha=sha,
                                              username=user["username"], audit=audit)
        except VersionsUnavailable as error:
            LOGGER.debug("versions_unavailable %s", error.code)
            raise _fail(503, "VERSIONS_NOT_CONFIGURED") from None
        except SwitchRefused as refused:
            raise _fail(refused.status, refused.code, refused.fields) from None
        return {"id": request_id}

    return router
