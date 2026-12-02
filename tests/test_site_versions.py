"""The Versions page API (automotive/site_versions.py): what the helper's files are reduced to,
and the switch request the site writes for the helper."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from automotive import channels, site_auth, site_versions
from automotive.site_guard import LIMITS, TokenBuckets
from automotive.site_versions import (
    CODES,
    MAX_COMMITS,
    MAX_FILE,
    SwitchRefused,
    VersionsStore,
    VersionsUnavailable,
)
from tests.test_site_admin import AdminCase
from tests.test_site_guard import NEW_PASSWORD, ORIGIN, PASSWORD, Clock

NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
A, B, C, D = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
POSIX = os.name == "posix"
SWITCH = "/api/admin/versions/switch"


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def commit(sha: str, **changes) -> dict:
    return {"sha": sha, "short": sha[:7], "date": iso(NOW - timedelta(days=1)),
            "subject": "Add a thing", "branches": ["main"], "main_line": True, "ci": "success",
            "on_server": True, "ran_on": ["everyone"],
            "can": {"everyone": None, "testers": None}, **changes}


def channel(sha: str, running: bool, **changes) -> dict:
    return {"installed": True, "sha": sha, "since": iso(NOW - timedelta(days=1)),
            "workers": {"running": running}, **changes}


def catalog(*commits: dict, generated: datetime | None = NOW, **changes) -> dict:
    return {"schema": 1, "generated_at": generated and iso(generated),
            "mirror": {"ok": True, "fetched_at": iso(NOW - timedelta(minutes=1))},
            "channels": {"everyone": channel(A, True), "testers": channel(B, False)},
            "commits": list(commits) or [commit(C), commit(A)], **changes}


def status(state: str = "building", **changes) -> dict:
    return {"id": "e" * 32, "state": state, "channel": "everyone", "from": A, "to": C,
            "requested_by": "boss", "requested_at": iso(NOW - timedelta(minutes=3)),
            "updated_at": iso(NOW - timedelta(minutes=1)), "finished_at": None, "code": None,
            "detail": "", **changes}


def entry(minutes: int, **changes) -> dict:
    return {"at": iso(NOW - timedelta(minutes=minutes)), "channel": "testers", "from": A,
            "to": B, "by": "panel:boss", "result": "done", **changes}


def put(state: Path, name: str, data) -> None:
    text = data if isinstance(data, str) else json.dumps(data)
    (state / name).write_text(text, encoding="utf-8")


def pending(state: Path) -> list[str]:
    folder = state / "requests"
    return sorted(os.listdir(folder)) if folder.exists() else []


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clock = Clock(NOW.timestamp())
        self.store = VersionsStore(self.state, clock=self.clock)
        env = mock.patch.dict(os.environ, {"TUZ_CHANNEL": ""})
        env.start()
        self.addCleanup(env.stop)

    def snapshot(self) -> dict:
        return self.store.snapshot(A)

    def refused(self, status: int, code: str, fields: dict | None = None, **ask) -> None:
        ask = {"channel": "testers", "sha": C, "username": "boss", **ask}
        with self.assertRaises(SwitchRefused) as caught:
            self.store.request_switch(**ask)
        self.assertEqual((caught.exception.status, caught.exception.code,
                          caught.exception.fields), (status, code, fields))
        self.assertEqual(pending(self.state), [])


class SnapshotTests(StoreCase):
    def test_a_catalog_reaches_the_page_as_written(self):
        listed = [commit(C, branches=["main", "feat/versions"], ci="pending",
                         can={"everyone": "CI_PENDING", "testers": None}, ran_on=["testers"]),
                  commit(A, on_server=True, ran_on=["everyone", "testers"])]
        put(self.state, "catalog.json", catalog(*listed))
        put(self.state, "status.json", status("queued"))
        put(self.state, "history.json", [entry(10), entry(5, by="ssh", result="failed")])
        self.assertEqual(self.snapshot(), {
            "site": {"release": A, "channel": "everyone"},
            "generated_at": iso(NOW), "stale": False,
            "mirror": {"ok": True, "fetched_at": iso(NOW - timedelta(minutes=1))},
            "channels": {"everyone": channel(A, True), "testers": channel(B, False)},
            "commits": listed, "status": status("queued"),
            "history": [entry(5, by="ssh", result="failed"), entry(10)]})

    def test_the_site_block_names_the_release_and_channel_of_this_process(self):
        put(self.state, "catalog.json", catalog())
        with mock.patch.dict(os.environ, {"TUZ_CHANNEL": "testers"}):
            self.assertEqual(self.store.snapshot(D)["site"], {"release": D, "channel": "testers"})

    def test_unknown_keys_are_dropped_at_every_level(self):
        extra = {"author": "Someone Private", "token": "secret-fixture"}
        raw = catalog(commit(C, **extra), **extra)
        raw["mirror"].update(extra)
        raw["channels"]["everyone"].update(extra)
        raw["channels"]["everyone"]["workers"].update(extra)
        raw["commits"][0]["can"].update(extra)
        put(self.state, "catalog.json", raw)
        put(self.state, "status.json", status(**extra))
        put(self.state, "history.json", [entry(1, **extra)])
        snapshot = self.snapshot()
        self.assertEqual(set(snapshot), {"site", "generated_at", "stale", "mirror", "channels",
                                         "commits", "status", "history"})
        for private in ("Someone Private", "secret-fixture"):
            self.assertNotIn(private, json.dumps(snapshot))
        self.assertEqual(snapshot["commits"], [commit(C)])
        self.assertEqual((snapshot["status"], snapshot["history"]), (status(), [entry(1)]))

    def test_strings_and_lists_are_capped_and_single_line(self):
        put(self.state, "catalog.json", catalog(commit(
            C, subject="x" * 500, short="y" * 40,
            branches=[f"feature/{index}" + "z" * 300 for index in range(30)] + ["", 7, None])))
        shown = self.snapshot()["commits"][0]
        self.assertEqual((len(shown["subject"]), shown["short"]), (120, "y" * 12))
        self.assertEqual(len(shown["branches"]), site_versions.MAX_BRANCHES)
        self.assertTrue(all(100 < len(name) <= 200 for name in shown["branches"]))
        put(self.state, "catalog.json", catalog(commit(C, subject="one\ntwo\x00three\u2028")))
        self.assertEqual(self.snapshot()["commits"][0]["subject"], "one two three")
        put(self.state, "status.json", status(detail="d" * 900, requested_by="u" * 90))
        shown = self.snapshot()["status"]
        self.assertEqual((len(shown["detail"]), len(shown["requested_by"])), (300, 32))

    def test_commits_are_capped_and_history_shows_the_newest_first(self):
        many = [commit(f"{index:040x}") for index in range(MAX_COMMITS + 20)]
        put(self.state, "catalog.json", catalog(*many))
        self.assertEqual(self.snapshot()["commits"], many[:MAX_COMMITS])
        # The helper appends, so 40 entries arrive oldest first; 15 of the newest are shown.
        put(self.state, "history.json", [entry(100 - index) for index in range(40)])
        shown = [row["at"] for row in self.snapshot()["history"]]
        self.assertEqual(shown, [iso(NOW - timedelta(minutes=minutes))
                                 for minutes in range(61, 76)])

    def test_history_may_be_wrapped_in_an_object_and_bad_rows_are_skipped(self):
        put(self.state, "catalog.json", catalog())
        put(self.state, "history.json", {"history": [entry(2), "x", 7, None, entry(1)]})
        self.assertEqual(self.snapshot()["history"], [entry(1), entry(2)])
        put(self.state, "history.json", {"other": [entry(1)]})
        self.assertEqual(self.snapshot()["history"], [])

    def test_anything_unreadable_in_a_commit_counts_against_it(self):
        broken = [
            commit(C, can={"everyone": None}),  # the testers answer is missing
            commit(A, can={"everyone": "NOT_A_CODE", "testers": ["CI_FAILED"]}),
            commit(B, can="yes"),
            {**commit(D), "can": None},
        ]
        put(self.state, "catalog.json", catalog(*broken))
        shown = self.snapshot()["commits"]
        self.assertEqual([item["can"] for item in shown], [
            {"everyone": None, "testers": "BAD_REQUEST"},
            {"everyone": "BAD_REQUEST", "testers": "BAD_REQUEST"},
            {"everyone": "BAD_REQUEST", "testers": "BAD_REQUEST"},
            {"everyone": "BAD_REQUEST", "testers": "BAD_REQUEST"}])

    def test_odd_values_fall_back_to_the_safe_reading(self):
        put(self.state, "catalog.json", catalog(
            commit(C, ci="green", main_line="true", on_server=1,
                   ran_on=["testers", "x", "everyone"], date="yesterday", short="",
                   branches="main"),
            commit("not-a-sha"), commit(A.upper()), {"subject": "no sha"}, "text", None,
            channels={"everyone": {"installed": "yes", "sha": "short", "since": "never",
                                   "workers": {"running": "yes"}}, "testers": 5}))
        snapshot = self.snapshot()
        self.assertEqual(snapshot["commits"], [commit(
            C, ci="unknown", main_line=False, on_server=False, ran_on=["everyone", "testers"],
            date="", short=C[:7], branches=[])])
        quiet = {"installed": False, "sha": "", "since": None, "workers": {"running": False}}
        self.assertEqual(snapshot["channels"], {"everyone": quiet, "testers": quiet})

    def test_status_with_an_unknown_state_or_code_is_not_shown_as_it_is(self):
        put(self.state, "catalog.json", catalog())
        put(self.state, "status.json", status("exploded"))
        self.assertIsNone(self.snapshot()["status"])
        put(self.state, "status.json", status("failed", code="BOOM", channel="staging",
                                              updated_at="soon", **{"from": "x", "to": C}))
        self.assertEqual(self.snapshot()["status"], status(
            "failed", code=None, channel="", updated_at=None, **{"from": ""}))
        put(self.state, "status.json", status("failed", code="BUSY"))
        self.assertEqual(self.snapshot()["status"]["code"], "BUSY")

    def test_the_catalog_is_stale_after_eight_minutes_or_without_a_time(self):
        put(self.state, "catalog.json", catalog(generated=NOW - timedelta(minutes=7, seconds=59)))
        self.assertIs(self.snapshot()["stale"], False)
        self.clock.advance(2)
        self.assertIs(self.snapshot()["stale"], True)
        for generated in (None, "last night", 12345):
            put(self.state, "catalog.json", {**catalog(), "generated_at": generated})
            shown = self.snapshot()
            self.assertEqual((shown["stale"], shown["generated_at"]), (True, None))
        put(self.state, "catalog.json", {**catalog(), "generated_at": "2026-12-02T10:00:00+00:00"})
        self.assertEqual((self.snapshot()["stale"], self.snapshot()["generated_at"]),
                         (False, "2026-12-02T10:00:00+00:00"))

    def test_without_a_usable_catalog_the_store_is_unavailable(self):
        def unavailable(code: str) -> None:
            with self.assertRaises(VersionsUnavailable) as caught:
                self.snapshot()
            self.assertEqual(caught.exception.code, code)

        with self.assertRaises(VersionsUnavailable) as caught:
            VersionsStore(self.state / "nowhere").snapshot(A)
        self.assertEqual(caught.exception.code, "NO_DIRECTORY")
        unavailable("NO_CATALOG")
        for text, code in (("{not json", "BAD_CATALOG"), ("[]", "BAD_CATALOG"),
                           ("null", "BAD_CATALOG"), ("[" * 100_000, "BAD_CATALOG"),
                           ("\xff\xfe", "BAD_CATALOG")):
            put(self.state, "catalog.json", text)
            unavailable(code)
        put(self.state, "catalog.json", " " * MAX_FILE + "{}")
        unavailable("BAD_CATALOG")
        (self.state / "catalog.json").unlink()
        (self.state / "catalog.json").mkdir()
        unavailable("BAD_CATALOG")

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "needs O_NOFOLLOW")
    def test_a_catalog_that_is_a_link_is_not_followed(self):
        put(self.state, "real.json", catalog())
        (self.state / "catalog.json").symlink_to(self.state / "real.json")
        with self.assertRaises(VersionsUnavailable):
            self.snapshot()

    def test_a_missing_damaged_or_huge_status_and_history_are_just_nothing(self):
        put(self.state, "catalog.json", catalog())
        self.assertEqual((self.snapshot()["status"], self.snapshot()["history"]), (None, []))
        for text in ("{oops", "[]", '{"state": 3}', " " * MAX_FILE + "{}"):
            put(self.state, "status.json", text)
            put(self.state, "history.json", text)
            shown = self.snapshot()
            self.assertEqual((shown["status"], shown["history"]), (None, []), text[:20])


class SwitchRequestTests(StoreCase):
    def setUp(self):
        super().setUp()
        put(self.state, "catalog.json", catalog(
            commit(C, can={"everyone": "CI_FAILED", "testers": None}), commit(A),
            commit(D, can={"everyone": None, "testers": "NO_TESTERS_FEATURE"})))

    def test_a_request_is_one_file_with_exactly_the_agreed_keys(self):
        request_id = self.store.request_switch(channel="testers", sha=C, username="boss")
        self.assertRegex(request_id, r"^[0-9a-f]{32}$")
        # The hidden temporary name is gone: the only entry is the finished file.
        self.assertEqual(pending(self.state), [f"{request_id}.json"])
        written = self.state / "requests" / f"{request_id}.json"
        self.assertEqual(json.loads(written.read_text(encoding="utf-8")), {
            "id": request_id, "channel": "testers", "sha": C, "requested_by": "boss",
            "requested_at": "2026-12-02T10:00:00Z"})
        self.assertLess(written.stat().st_size, 2048)
        if POSIX:
            self.assertEqual(written.stat().st_mode & 0o777, 0o600)
            self.assertEqual((self.state / "requests").stat().st_mode & 0o777, 0o700)

    def test_every_request_gets_its_own_id_once_the_helper_has_taken_the_last(self):
        first = self.store.request_switch(channel="testers", sha=C, username="boss")
        (self.state / "requests" / f"{first}.json").unlink()
        second = self.store.request_switch(channel="everyone", sha=D, username="boss")
        self.assertNotEqual(first, second)

    def test_the_audit_runs_after_every_check_and_before_anything_is_written(self):
        seen = []

        def audit(detail: dict) -> None:
            seen.append((detail, pending(self.state)))

        self.store.request_switch(channel="testers", sha=C, username="boss", audit=audit)
        self.assertEqual(seen, [({"channel": "testers", "from": B, "to": C}, [])])
        # A refused request is never audited by the store.
        seen.clear()
        for ask in ({"sha": A * 2}, {"channel": "everyone"}, {"sha": D, "channel": "testers"}):
            with self.assertRaises(SwitchRefused):
                self.store.request_switch(**{"channel": "testers", "sha": C, "username": "boss",
                                             **ask, "audit": audit})
        self.assertEqual(seen, [])

    def test_a_failing_audit_stops_the_request_and_leaves_no_file(self):
        def audit(detail: dict) -> None:
            raise RuntimeError("audit table unavailable")

        with self.assertRaises(RuntimeError):
            self.store.request_switch(channel="testers", sha=C, username="boss", audit=audit)
        self.assertEqual(pending(self.state), [])

    def test_a_stale_catalog_refuses_before_anything_else(self):
        put(self.state, "catalog.json", catalog(commit(C), generated=NOW - timedelta(minutes=9)))
        self.refused(503, "VERSIONS_STALE")
        self.refused(503, "VERSIONS_STALE", sha="f" * 40)
        put(self.state, "catalog.json", {**catalog(commit(C)), "generated_at": None})
        self.refused(503, "VERSIONS_STALE")

    def test_an_unknown_commit_is_not_found_and_so_is_one_past_the_cap(self):
        self.refused(404, "NOT_FOUND", sha="f" * 40)
        self.refused(404, "NOT_FOUND", sha="not a sha")
        many = [commit(f"{index:040x}") for index in range(MAX_COMMITS + 1)]
        put(self.state, "catalog.json", catalog(*many))
        self.refused(404, "NOT_FOUND", sha=many[-1]["sha"])

    def test_a_commit_the_channel_may_not_have_is_refused_with_the_reason(self):
        self.refused(422, "NOT_ELIGIBLE", {"reason": "CI_FAILED"}, channel="everyone")
        self.refused(422, "NOT_ELIGIBLE", {"reason": "NO_TESTERS_FEATURE"}, sha=D)
        for code in CODES:
            put(self.state, "catalog.json", catalog(commit(C, can={"everyone": code,
                                                                    "testers": code})))
            self.refused(422, "NOT_ELIGIBLE", {"reason": code})
        put(self.state, "catalog.json", catalog(commit(C, can={"everyone": "x", "testers": None})))
        self.refused(422, "NOT_ELIGIBLE", {"reason": "BAD_REQUEST"}, channel="everyone")

    def test_a_waiting_request_or_a_running_switch_keeps_the_next_one_out(self):
        (self.state / "requests").mkdir()
        (self.state / "requests" / ("f" * 32 + ".json")).write_text("{}")
        self.assertEqual(pending(self.state), ["f" * 32 + ".json"])
        with self.assertRaises(SwitchRefused) as caught:
            self.store.request_switch(channel="testers", sha=C, username="boss")
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "SWITCH_BUSY"))
        self.assertEqual(pending(self.state), ["f" * 32 + ".json"])
        (self.state / "requests" / ("f" * 32 + ".json")).unlink()
        for state in ("queued", "checking", "building", "preflight", "switching", "verifying"):
            put(self.state, "status.json", status(state))
            with self.assertRaises(SwitchRefused) as caught:
                self.store.request_switch(channel="testers", sha=C, username="boss")
            self.assertEqual((caught.exception.status, caught.exception.code),
                             (409, "SWITCH_BUSY"), state)
        self.assertEqual(pending(self.state), [])

    def test_a_finished_old_or_unreadable_status_does_not_block(self):
        for text in (status("done"), status("failed"), status("rolled_back"),
                     status("failed_rollback"),
                     status("building", updated_at=iso(NOW - timedelta(minutes=31))),
                     status("building", updated_at="garbage"), "{oops", status("nonsense")):
            put(self.state, "status.json", text)
            request_id = self.store.request_switch(channel="testers", sha=C, username="boss")
            (self.state / "requests" / f"{request_id}.json").unlink()
        put(self.state, "status.json",
            status("building", updated_at=iso(NOW - timedelta(minutes=29))))
        self.refused(409, "SWITCH_BUSY")

    def test_a_leftover_temporary_file_does_not_count_as_a_request(self):
        (self.state / "requests").mkdir()
        (self.state / "requests" / (".x" * 8 + ".tmp")).write_text("half")
        request_id = self.store.request_switch(channel="testers", sha=C, username="boss")
        self.assertIn(f"{request_id}.json", pending(self.state))

    def test_the_checks_come_in_a_fixed_order(self):
        # Stale first (nothing in the catalog can be trusted), then the commit, then what the
        # channel may have, then whether a switch is already going.
        (self.state / "requests").mkdir()
        (self.state / "requests" / ("f" * 32 + ".json")).write_text("{}")
        for ask, expected in (({"sha": "f" * 40}, (404, "NOT_FOUND")),
                              ({"channel": "everyone"}, (422, "NOT_ELIGIBLE")),
                              ({}, (409, "SWITCH_BUSY"))):
            with self.assertRaises(SwitchRefused) as caught:
                self.store.request_switch(**{"channel": "testers", "sha": C, "username": "boss",
                                             **ask})
            self.assertEqual((caught.exception.status, caught.exception.code), expected)
        put(self.state, "catalog.json", catalog(commit(C), generated=NOW - timedelta(hours=1)))
        with self.assertRaises(SwitchRefused) as caught:
            self.store.request_switch(channel="testers", sha="f" * 40, username="boss")
        self.assertEqual(caught.exception.code, "VERSIONS_STALE")

    def test_the_helper_only_gets_requests_it_will_accept(self):
        self.refused(422, "INVALID_FIELDS", {"channel": "INVALID"}, channel="staging")
        # The helper compares the name with the site's own pattern.
        self.assertEqual(site_versions.USERNAME.pattern, site_auth.USERNAME.pattern)
        self.assertEqual(site_auth.USERNAME.pattern, r"^[a-z0-9][a-z0-9._-]{2,31}$")
        for name in ("Boss", "ab", "-boss", "b" * 33, "bo ss", "", "bo\n"):
            self.refused(422, "BAD_REQUEST", username=name)
        for name in ("boss", "b.o_s-s", "b" * 32, "a1b"):
            request_id = self.store.request_switch(channel="testers", sha=C, username=name)
            (self.state / "requests" / f"{request_id}.json").unlink()

    def test_without_a_catalog_or_a_writable_folder_the_store_is_unavailable(self):
        with self.assertRaises(VersionsUnavailable):
            VersionsStore(self.state / "nowhere").request_switch(
                channel="testers", sha=C, username="boss")
        (self.state / "requests").write_text("a file, not a folder")
        with self.assertRaises(VersionsUnavailable) as caught:
            self.store.request_switch(channel="testers", sha=C, username="boss")
        self.assertEqual(caught.exception.code, "NO_REQUESTS")

    def test_a_temporary_name_that_is_already_taken_is_never_written_to(self):
        (self.state / "requests").mkdir()
        taken = self.state / "requests" / (".%s.tmp" % ("a" * 32))
        taken.write_text("planted")
        with mock.patch.object(site_versions.secrets, "token_hex", return_value="a" * 32):
            with self.assertRaises(VersionsUnavailable):
                self.store.request_switch(channel="testers", sha=C, username="boss")
        self.assertEqual([name for name in pending(self.state) if name.endswith(".json")], [])

    def test_a_write_that_fails_leaves_nothing_behind(self):
        (self.state / "requests").mkdir()
        with mock.patch.object(site_versions.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(VersionsUnavailable):
                self.store.request_switch(channel="testers", sha=C, username="boss")
        self.assertEqual(pending(self.state), [])

    def test_requests_made_at_once_write_exactly_one_file(self):
        outcomes: list = []
        gate = threading.Barrier(8)

        def ask() -> None:
            gate.wait()
            try:
                outcomes.append(self.store.request_switch(channel="testers", sha=C,
                                                          username="boss"))
            except SwitchRefused as refused:
                outcomes.append(refused.code)

        threads = [threading.Thread(target=ask) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(outcomes.count("SWITCH_BUSY"), 7)
        (written,) = [item for item in outcomes if item != "SWITCH_BUSY"]
        self.assertEqual(pending(self.state), [f"{written}.json"])


class ContractTests(unittest.TestCase):
    def test_the_codes_are_the_ones_shared_with_the_helper(self):
        self.assertEqual(set(CODES), {
            "NOT_ON_MAIN", "CI_FAILED", "CI_PENDING", "CI_UNKNOWN", "NO_VERSIONS_FEATURE",
            "NO_TESTERS_FEATURE", "NEEDS_MIGRATION", "PROTOCOL_MISMATCH", "ALREADY_RUNNING",
            "NOT_INSTALLED", "COOLDOWN", "BAD_REQUEST", "MIRROR_UNAVAILABLE", "BUILD_FAILED",
            "PREFLIGHT_FAILED", "HEALTH_FAILED", "INTERRUPTED", "BUSY"})
        self.assertEqual(site_versions.CHANNELS, ("everyone", "testers"))
        self.assertEqual(set(site_versions.STATES), {
            "queued", "checking", "building", "preflight", "switching", "verifying", "done",
            "failed", "rolled_back", "failed_rollback"})

    def test_the_request_name_check_is_the_sign_in_one(self):
        # tests/test_tuz_release.py compares the helper's constant with this pattern.
        self.assertIs(site_versions.USERNAME, site_auth.USERNAME)


class VersionsCase(AdminCase):
    """AdminCase with the page's state folder in a throwaway directory."""

    async def asyncSetUp(self) -> None:
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.clock = Clock(NOW.timestamp())
        self.store = VersionsStore(self.state, clock=self.clock)
        env = mock.patch.dict(os.environ, {"TUZ_CHANNEL": ""})
        env.start()
        self.addCleanup(env.stop)
        await super().asyncSetUp()

    def serve(self, settings=None, **kwargs):
        kwargs.setdefault("versions", {"store": self.store})
        return super().serve(settings, **kwargs)

    def body(self, **changes) -> dict:
        return {"channel": "testers", "sha": C, "password": PASSWORD, **changes}

    async def switch(self, body=None, **kwargs):
        return await self.call("POST", SWITCH, self.body() if body is None else body, **kwargs)

    def files(self) -> list[str]:
        return pending(self.state)

    def switch_rows(self) -> list[dict]:
        return [row for row in self.repo.audits if row["action"] == "release.switch_requested"]


class AccessTests(VersionsCase):
    ROUTES = (("GET", "/api/admin/versions"), ("POST", SWITCH))

    async def test_an_employee_is_refused_before_anything_is_read_or_checked(self):
        put(self.state, "catalog.json", catalog())
        for method, path in self.ROUTES:
            response = await self.call(method, path, self.body() if method == "POST" else None,
                                       who=self.employee)
            with self.subTest(path=path):
                self.assert_refused(response, 403, "ADMIN_ONLY")
        # No password was looked at (and so none counted), nothing written or audited.
        self.assertEqual(self.repo.calls, [])
        self.assertEqual((self.repo.audits, self.files()), ([], []))
        # The role is judged before the body too: a broken body is still just 403.
        response = await self.call("POST", SWITCH, b"{oops", who=self.employee)
        self.assert_refused(response, 403, "ADMIN_ONLY")

    async def test_anonymous_callers_are_not_signed_in(self):
        put(self.state, "catalog.json", catalog())
        for method, path in self.ROUTES:
            response = await self.client.request(method, path, json=self.body())
            with self.subTest(path=path):
                self.assert_refused(response, 401, "NOT_SIGNED_IN")
        self.assertEqual((self.repo.calls, self.files()), ([], []))

    async def test_the_switch_needs_the_csrf_header_and_the_origin(self):
        put(self.state, "catalog.json", catalog())
        cookie = {"Cookie": self.admin["Cookie"]}
        for headers, code in (({**cookie, **ORIGIN}, "CSRF_REQUIRED"),
                              ({**cookie, "X-CSRF-Token": self.admin["X-CSRF-Token"]},
                               "ORIGIN_REQUIRED")):
            response = await self.client.post(SWITCH, json=self.body(), headers=headers)
            self.assertEqual((response.status_code, response.json()),
                             (403, {"detail": {"code": code}}))
        self.assertEqual((self.repo.audits, self.files()), ([], []))

    async def test_the_switch_body_is_capped_before_the_route_sees_it(self):
        put(self.state, "catalog.json", catalog())
        response = await self.switch(self.body(password="p" * 5000))
        self.assertEqual((response.status_code, response.json()),
                         (413, {"detail": {"code": "REQUEST_TOO_LARGE"}}))
        self.assertEqual(self.repo.calls, [])


class VersionsRouteTests(VersionsCase):
    async def test_the_page_gets_the_whitelisted_snapshot(self):
        put(self.state, "catalog.json", catalog(commit(C, author="Someone Private")))
        put(self.state, "status.json", status("done", finished_at=iso(NOW), code="BUSY"))
        put(self.state, "history.json", [entry(4)])
        with mock.patch.object(channels, "release_sha", return_value=A):
            response = await self.call("GET", "/api/admin/versions")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            "site": {"release": A, "channel": "everyone"}, "generated_at": iso(NOW),
            "stale": False, "mirror": {"ok": True, "fetched_at": iso(NOW - timedelta(minutes=1))},
            "channels": {"everyone": channel(A, True), "testers": channel(B, False)},
            "commits": [commit(C)],
            "status": status("done", finished_at=iso(NOW), code="BUSY"), "history": [entry(4)]})
        self.assertNotIn("Someone Private", response.text)
        self.assertEqual(self.repo.calls, [])  # plain file reads: no database
        self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_a_stale_catalog_is_flagged_and_still_shown(self):
        put(self.state, "catalog.json", catalog(generated=NOW - timedelta(minutes=20)))
        body = (await self.call("GET", "/api/admin/versions")).json()
        self.assertIs(body["stale"], True)
        self.assertEqual(len(body["commits"]), 2)

    async def test_without_a_catalog_every_route_answers_not_configured(self):
        response = await self.call("GET", "/api/admin/versions")
        self.assert_refused(response, 503, "VERSIONS_NOT_CONFIGURED")
        response = await self.switch()
        self.assert_refused(response, 503, "VERSIONS_NOT_CONFIGURED")
        put(self.state, "catalog.json", "{broken")
        response = await self.call("GET", "/api/admin/versions")
        self.assert_refused(response, 503, "VERSIONS_NOT_CONFIGURED")
        self.assertEqual((self.files(), self.switch_rows()), ([], []))
        # The rest of the dashboard is unaffected.
        self.assertEqual((await self.call("GET", "/api/admin/overview")).status_code, 200)

    async def test_the_real_wiring_reads_the_folder_named_in_the_settings(self):
        put(self.state, "catalog.json", catalog())
        client = self.serve(replace(self.settings, release_state_dir=str(self.state)),
                            versions=None)
        admin = await self.sign_in(client)
        response = await client.get("/api/admin/versions", headers=admin)
        self.assertEqual((response.status_code, len(response.json()["commits"])), (200, 2))
        missing = self.serve(replace(self.settings, release_state_dir=str(self.state / "x")),
                             versions=None)
        response = await missing.get("/api/admin/versions", headers=admin)
        self.assert_refused(response, 503, "VERSIONS_NOT_CONFIGURED")


class SwitchRouteTests(VersionsCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        put(self.state, "catalog.json", catalog(
            commit(C, can={"everyone": "CI_PENDING", "testers": None}),
            commit(A, can={"everyone": "ALREADY_RUNNING", "testers": None}),
            commit(D, can={"everyone": None, "testers": "NO_TESTERS_FEATURE"})))

    async def test_a_switch_is_audited_and_then_left_as_a_request_for_the_helper(self):
        response = await self.switch()
        self.assertEqual(response.status_code, 202, response.text)
        request_id = response.json()["id"]
        self.assertEqual(set(response.json()), {"id"})
        self.assertEqual(self.files(), [f"{request_id}.json"])
        written = json.loads((self.state / "requests" / f"{request_id}.json").read_text())
        self.assertEqual(written, {
            "id": request_id, "channel": "testers", "sha": C, "requested_by": "boss",
            "requested_at": "2026-12-02T10:00:00Z"})
        self.assertTrue(site_auth.USERNAME.fullmatch(written["requested_by"]))
        (row,) = self.switch_rows()
        self.assertEqual((row["actor_username"], row["target"], row["detail"]),
                         ("boss", C[:12], {"channel": "testers", "from": B, "to": C}))
        self.assertTrue(row["client_ip"])
        self.assertNotIn(PASSWORD, str(self.repo.audits) + json.dumps(written))
        self.assertNotIn(PASSWORD, response.text)

    async def test_the_everyone_channel_is_switched_the_same_way(self):
        response = await self.switch(self.body(channel="everyone", sha=D))
        self.assertEqual(response.status_code, 202, response.text)
        (row,) = self.switch_rows()
        self.assertEqual(row["detail"], {"channel": "everyone", "from": A, "to": D})

    async def test_the_audit_row_is_written_before_the_request_file_exists(self):
        seen = []
        original = self.repo.audit

        def spy(*args, **kwargs):
            seen.append(self.files())
            return original(*args, **kwargs)

        self.repo.audit = spy
        self.assertEqual((await self.switch()).status_code, 202)
        self.assertEqual(seen, [[]])

    async def test_a_failing_audit_answers_503_and_leaves_no_request(self):
        self.repo.failing.add("audit")
        response = await self.switch()
        self.assert_refused(response, 503, "AUDIT_UNAVAILABLE")
        self.assertEqual(self.files(), [])
        self.assertNotIn("connection details withheld", response.text)
        self.repo.failing.clear()
        self.assertEqual((await self.switch()).status_code, 202)  # nothing was left blocking

    async def test_a_wrong_password_is_refused_audited_and_writes_nothing(self):
        response = await self.switch(self.body(password="wrong-password-1"))
        self.assert_refused(response, 401, "INVALID_CREDENTIALS")
        self.assertEqual(self.files(), [])
        self.assertEqual([row["action"] for row in self.repo.audits], ["auth.step_up_failed"])
        self.assertEqual((self.repo.audits[0]["actor_username"], self.repo.audits[0]["target"]),
                         ("boss", "boss"))
        self.assertNotIn("wrong-password-1", str(self.repo.audits) + response.text)

    async def test_the_password_is_asked_before_the_catalog_is_consulted(self):
        # Someone without the password learns nothing about which commits exist or may go.
        for change in ({"sha": "f" * 40}, {"sha": D}, {"channel": "everyone", "sha": C}):
            response = await self.switch(self.body(password="wrong-password-1", **change))
            self.assert_refused(response, 401, "INVALID_CREDENTIALS")
        self.assertEqual(self.files(), [])

    async def test_guessing_the_password_is_throttled_and_shares_the_password_change_throttle(self):
        for _ in range(5):
            response = await self.switch(self.body(password="wrong-password-1"))
            self.assert_refused(response, 401, "INVALID_CREDENTIALS")
        # Even the right password waits now, here and for the password change.
        self.assert_refused(await self.switch(), 429, "TOO_MANY_ATTEMPTS")
        response = await self.call("POST", "/api/auth/password",
                                   {"current": PASSWORD, "new": NEW_PASSWORD})
        self.assertEqual((response.status_code, response.json()),
                         (429, {"detail": {"code": "TOO_MANY_ATTEMPTS"}}))
        self.assertEqual((self.files(), self.switch_rows()), ([], []))

    async def test_a_successful_switch_does_not_rotate_the_session(self):
        self.assertEqual((await self.switch()).status_code, 202)
        response = await self.call("GET", "/api/auth/session")
        self.assertEqual(response.status_code, 200)

    async def test_the_catalog_decides_and_each_refusal_has_its_code(self):
        cases = (
            (self.body(sha="f" * 40), 404, "NOT_FOUND", None),
            (self.body(channel="everyone", sha=C), 422, "NOT_ELIGIBLE", {"reason": "CI_PENDING"}),
            (self.body(channel="everyone", sha=A), 422, "NOT_ELIGIBLE",
             {"reason": "ALREADY_RUNNING"}),
            (self.body(sha=D), 422, "NOT_ELIGIBLE", {"reason": "NO_TESTERS_FEATURE"}),
        )
        for body, status_code, code, fields in cases:
            response = await self.switch(body)
            with self.subTest(code=code, fields=fields):
                self.assert_refused(response, status_code, code, fields)
        put(self.state, "catalog.json", catalog(commit(C), generated=NOW - timedelta(minutes=30)))
        self.assert_refused(await self.switch(), 503, "VERSIONS_STALE")
        put(self.state, "catalog.json", catalog(commit(C)))
        put(self.state, "status.json", status("building"))
        self.assert_refused(await self.switch(), 409, "SWITCH_BUSY")
        self.assertEqual((self.files(), self.switch_rows()), ([], []))

    async def test_a_second_switch_waits_for_the_helper_to_take_the_first(self):
        self.assertEqual((await self.switch()).status_code, 202)
        self.assert_refused(await self.switch(), 409, "SWITCH_BUSY")
        self.assertEqual((len(self.files()), len(self.switch_rows())), (1, 1))

    async def test_a_body_with_the_wrong_shape_is_refused_with_codes_and_no_password_check(self):
        cases = (
            ({}, {"channel": "REQUIRED", "sha": "REQUIRED", "password": "REQUIRED"}),
            (self.body(extra="x"), {"extra": "UNKNOWN"}),
            (self.body(channel="staging"), {"channel": "INVALID"}),
            (self.body(channel=["testers"]), {"channel": "INVALID"}),
            (self.body(sha=C.upper()), {"sha": "INVALID"}),
            (self.body(sha=C[:12]), {"sha": "INVALID"}),
            (self.body(sha=C + "0"), {"sha": "INVALID"}),
            (self.body(sha=5), {"sha": "INVALID"}),
            (self.body(password=""), {"password": "INVALID"}),
            (self.body(password=12345), {"password": "INVALID"}),
            (self.body(password="p" * 513), {"password": "INVALID"}),
            ({"channel": "testers", "sha": C}, {"password": "REQUIRED"}),
        )
        for body, fields in cases:
            response = await self.switch(body)
            with self.subTest(body={key: value for key, value in body.items()
                                    if key != "password"}):
                self.assert_refused(response, 422, "INVALID_FIELDS", fields)
        for raw in (b"{oops", b"[]", b'"text"', b"null", b""):
            response = await self.switch(raw)
            with self.subTest(raw=raw):
                self.assert_refused(response, 422, "INVALID_FIELDS")
        self.assertEqual(self.repo.calls, [])  # no account was looked up, none throttled
        self.assertEqual((self.files(), self.repo.audits), ([], []))

    async def test_the_password_in_a_refused_body_is_never_echoed(self):
        response = await self.switch(self.body(channel="staging"))
        self.assertNotIn(PASSWORD, response.text)
        response = await self.switch(self.body(**{PASSWORD: "x"}))
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("secret", response.text)


class RateLimitTests(VersionsCase):
    async def test_the_switch_has_its_own_small_allowance_per_address(self):
        clock = Clock()
        put(self.state, "catalog.json", catalog())
        client = self.serve(buckets=TokenBuckets(clock=clock))
        admin = await self.sign_in(client)
        body = self.body(sha="f" * 40)  # right password, unknown commit: 404 every time
        for _ in range(LIMITS["step_up"][0]):
            response = await client.post(SWITCH, headers=admin, json=body)
            self.assertEqual(response.status_code, 404, response.text)
        lookups = self.repo.calls.count("user_with_hash")
        response = await client.post(SWITCH, headers=admin, json=body)
        self.assertEqual((response.status_code, response.json()),
                         (429, {"detail": {"code": "RATE_LIMITED"}}))
        self.assertEqual(response.headers["retry-after"], "10")
        self.assertEqual(self.repo.calls.count("user_with_hash"), lookups)  # not even hashed
        # Reading the page and the other admin routes draw on the admin bucket, not this one.
        self.assertEqual((await client.get("/api/admin/versions", headers=admin)).status_code, 200)
        self.assertEqual((await client.get("/api/admin/overview", headers=admin)).status_code, 200)
        clock.advance(60 / LIMITS["step_up"][1] + 0.1)
        response = await client.post(SWITCH, headers=admin, json=body)
        self.assertEqual(response.status_code, 404)

    async def test_reading_the_page_never_uses_up_the_switch_allowance(self):
        clock = Clock()
        put(self.state, "catalog.json", catalog())
        client = self.serve(buckets=TokenBuckets(clock=clock))
        admin = await self.sign_in(client)
        for _ in range(LIMITS["step_up"][0] * 3):
            self.assertEqual((await client.get("/api/admin/versions", headers=admin)).status_code,
                             200)
        response = await client.post(SWITCH, headers=admin, json=self.body(sha="f" * 40))
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
