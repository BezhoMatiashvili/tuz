"""The testers' copy of the website (automotive/channels.py): its ribbon, the release check and
the alarms' pruning, which only the everyone copy does."""

from __future__ import annotations

import os
import time
import unittest
from unittest import mock

from automotive import channels
from automotive.live_web import LiveRecorder
from automotive.site_catalog import Catalog
from tests import test_site_guard as guard
from tests import test_site_seo as seo

SHA = "5ca9938dc01d6cf46d1d8226e756f6fbd71476cc"
RIBBON = "სატესტო ვერსია"


class ReleaseTests(guard.SiteAppCase):
    async def pages(self) -> list[str]:
        """A landing page of each language, the sign-in page, a parts page and the dashboard."""
        async with self.serve(catalog=Catalog.from_rows(seo.ROWS)) as client:
            texts = []
            for path in ("/", "/en", "/login", "/parts/toyota"):
                response = await client.get(path)
                self.assertEqual(response.status_code, 200, path)
                texts.append(response.text)
            headers = await self.sign_in(client)
            dashboard = await client.get("/admin", headers={"Cookie": headers["Cookie"]})
            self.assertEqual(dashboard.status_code, 200)
            return [*texts, dashboard.text]

    async def test_only_the_testers_copy_wears_the_ribbon(self):
        for text in await self.pages():
            self.assertNotIn(RIBBON, text)
        with mock.patch.dict(os.environ, {"TUZ_CHANNEL": "testers"}), \
                mock.patch.object(channels, "release_sha", return_value=SHA):
            for text in await self.pages():
                self.assertIn(f"{RIBBON} {SHA[:7]}", text)

    async def test_a_direct_local_caller_reads_what_runs(self):
        async with self.serve(peer=("127.0.0.1", 50000), base_url="http://127.0.0.1:8767") as local:
            answer = await local.get("/api/v1/operator/release")
            self.assertEqual(answer.status_code, 200, answer.text)
            body = answer.json()
            self.assertEqual((body["channel"], body["protocol"], body["release"]),
                             ("everyone", channels.PROTOCOL, ""))
            self.assertIn(body["catalog_loaded"], (True, False))
            forwarded = await local.get("/api/v1/operator/release",
                                        headers={"X-Forwarded-For": "203.0.113.9"})
            self.assertEqual(forwarded.status_code, 404)
        async with self.serve(peer=("203.0.113.9", 50000)) as remote:
            self.assertEqual((await remote.get("/api/v1/operator/release")).status_code, 404)


class PruneStore:
    def __init__(self) -> None:
        self.pruned = 0

    def usable(self) -> bool:
        return True

    def web_prune(self, days) -> None:
        self.pruned += 1

    def close_stale_failed(self, hours) -> None:
        pass

    def web_muted_keys(self) -> list:
        return []


class PruneTests(unittest.TestCase):
    def pruned_by(self, **options) -> int:
        store = PruneStore()
        recorder = LiveRecorder(store, **options)
        self.addCleanup(recorder.close)
        end = time.monotonic() + 2.0
        while not store.pruned and time.monotonic() < end:
            time.sleep(0.02)
        recorder.close()
        return store.pruned

    def test_the_everyone_copy_prunes_and_the_testers_copy_does_not(self):
        self.assertEqual(self.pruned_by(), 1)
        self.assertEqual(self.pruned_by(prune=False), 0)


if __name__ == "__main__":
    unittest.main()
