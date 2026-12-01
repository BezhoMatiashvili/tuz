"""Release channels (automotive/channels.py): the main Messenger worker and the testers' worker on
one database. Two workers share one store: the fake below, and the real MetaStore on a disposable
PostgreSQL database (skipped without WAREHOUSE_TEST_ADMIN_DATABASE_URL).
"""

from __future__ import annotations

import contextlib
import io
import itertools
import json
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from automotive import channels, messenger_turns
from automotive.messenger_turns import TurnsWorker
from automotive.meta_graph import GraphError
from automotive.meta_store import ANY_CONTEXT, BUSY, CLAIM_SECONDS
from tests import test_messenger_worker as base
from tests.test_messenger_worker import (
    ADMIN_PSID,
    ANSWER,
    OTHER,
    PAGE,
    PSID,
    FakeEngine,
    WorkerCase,
    failure,
    ok,
)

TEST_ANSWER = "ტესტ-ვერსიის პასუხი"


class FakeLock:
    def __init__(self, store: LaneStore, key: int) -> None:
        self.store, self.key, self.held = store, key, False

    def hold(self) -> bool:
        if not self.held and self.key in self.store.held:
            return False
        self.store.held.add(self.key)
        self.held = True
        return True

    def release(self) -> None:
        if self.held:
            self.store.held.discard(self.key)
            self.held = False


class LaneStore(base.FakeStore):
    """The fake store with MetaStore's channel methods and their rules."""

    def __init__(self, clock) -> None:
        super().__init__(clock)
        self.held: set[int] = set()
        self.saves = itertools.count(1)

    def lane_lock(self, key) -> FakeLock:
        return FakeLock(self, key)

    def lanes(self) -> tuple[bool, bool]:
        return channels.LANE_AWARE in self.held, channels.TESTERS_ALIVE in self.held

    def attempted(self, psid, mid) -> bool:
        return any(row["psid"] == psid and row["channel"] in ("messenger", "notice")
                   and (row["trigger_key"] == mid or mid in row["trigger_keys"])
                   for row in self.reply_rows)

    def claim_reply(self, channel, psid, trigger_key, trigger_keys=(), *, ignore_app_ids=()):
        with self.lock:
            if self.lanes()[1]:
                if self.attempted(psid, trigger_key):
                    return None
                since = self.clock.now() - timedelta(seconds=CLAIM_SECONDS)
                if any(row["psid"] == psid and row["status"] == "pending"
                       and row["channel"] in ("messenger", "notice") and row["started_at"] > since
                       for row in self.reply_rows):
                    return BUSY
                waiting = {row["mid"] for row in self.unanswered_customer_messages(
                    psid, ignore_app_ids=ignore_app_ids)}
                if not waiting.issuperset(trigger_keys):
                    return BUSY
            return self.start_reply(channel, psid, trigger_key, trigger_keys)

    def sent_by_bot(self, mid) -> bool:
        return any(mid in row["sent_mids"] for row in self.reply_rows)

    def save_engine_state(self, psid, state, *, cleared_at=ANY_CONTEXT,
                          state_at=ANY_CONTEXT) -> bool:
        thread = self.threads.get(psid)
        if state_at is not ANY_CONTEXT and thread and thread["engine_state_at"] != state_at:
            return False
        saved = super().save_engine_state(psid, state, cleared_at=cleared_at)
        if saved:
            thread["engine_state_at"] = next(self.saves)
        return saved


class TestersEngine(FakeEngine):
    """The testers' release: its answers say so."""

    def respond(self, state, text, **options):
        if not self.results:
            self.results.append(ok(TEST_ANSWER))
        return super().respond(state, text, **options)


class LaneCase(WorkerCase):
    def setUp(self) -> None:
        with mock.patch.object(base, "FakeStore", LaneStore):
            super().setUp()
        self.worker._hold_lane()  # what start() does
        self.testers_engine = TestersEngine()
        self.testers = self.make_testers()
        self.mark_tester(PSID)

    def make_testers(self) -> TurnsWorker:
        return TurnsWorker(self.ctx, self.testers_engine, typing_seconds=self.typing_seconds)

    def mark_tester(self, psid: str, marked: bool = True) -> None:
        self.store.upsert_thread(psid, PAGE)
        self.store.threads[psid]["bot_tester"] = marked

    def arrive(self, text: str, **options) -> str:
        """The customer writes; the main worker stores it and the testers' worker sees it."""
        mid = self.say(text, **options)
        self.pump()
        self.testers.poll_testers()
        return mid

    def run_testers(self, seconds: float = 5) -> dict:
        self.clock.advance(seconds)
        return self.testers.run_due_bursts()


class RoutingTests(LaneCase):
    def test_without_a_testers_worker_nothing_changes(self):
        mid, results = self.turn("ხუნდები")
        self.assertEqual(results, {PSID: "sent"})
        self.assertEqual(self.graph.texts(), [ANSWER])
        self.assertEqual(self.reply(mid)["status"], "sent")
        self.assertEqual(self.testers_engine.calls, [])
        self.assertEqual(self.store.lanes(), (True, False))

    def test_a_tester_is_answered_once_by_the_testers_worker_and_others_by_the_main_one(self):
        mid = self.arrive("Camry 2015 ხუნდები")
        self.arrive("ზეთი გაქვთ?", psid=OTHER)
        self.assertEqual(self.later(5), {PSID: "other_lane", OTHER: "sent"})
        self.assertEqual(self.testers.run_due_bursts(), {PSID: "sent"})
        self.assertEqual(self.later(15), {PSID: "nothing"})
        self.assertEqual(self.graph.texts(PSID), [TEST_ANSWER])
        self.assertEqual(self.graph.texts(OTHER), [ANSWER])
        self.assertEqual([call["text"] for call in self.testers_engine.calls],
                         ["Camry 2015 ხუნდები"])
        self.assertEqual(self.reply(mid)["status"], "sent")
        self.assertEqual(self.later(60), {})

    def test_the_main_worker_does_not_warm_its_engine_for_a_testers_chat(self):
        self.testers.poll_testers()
        self.say("ხუნდები")
        self.pump()
        self.assertEqual(self.engine.prepared, 0)

    def test_beside_a_worker_from_before_channels_the_testers_worker_is_idle(self):
        self.worker._release_lane()  # such a release holds no lock
        self.arrive("ხუნდები")
        self.assertEqual(self.run_testers(), {})
        self.assertEqual(self.worker.run_due_bursts(), {PSID: "sent"})
        self.assertEqual(self.graph.texts(), [ANSWER])

    def test_an_engine_still_loading_leaves_the_chat_to_the_main_worker(self):
        self.testers_engine.ready = False
        self.arrive("ხუნდები")
        self.assertEqual(self.store.lanes(), (True, False))
        self.assertEqual(self.later(5), {PSID: "sent"})

    def test_a_testers_worker_that_dies_hands_the_chat_back(self):
        self.arrive("ხუნდები")
        self.assertEqual(self.later(5), {PSID: "other_lane"})
        self.testers._release_lane()
        self.assertEqual(self.later(15), {PSID: "sent"})
        self.assertEqual(self.graph.texts(), [ANSWER])

    def test_a_stuck_testers_worker_is_taken_over_and_never_answers_late(self):
        self.arrive("ხუნდები")
        self.assertEqual(self.later(5), {PSID: "other_lane"})
        self.assertEqual(self.later(90), {PSID: "sent"})
        self.assertEqual(self.testers.run_due_bursts(), {PSID: "nothing"})
        self.assertEqual(self.graph.texts(), [ANSWER])
        self.assertEqual(self.testers_engine.calls, [])

    def test_what_testers_skip_is_not_answered_by_the_main_worker_either(self):
        self.store.threads[PSID]["bot_enabled"] = False
        mid = self.arrive("ხუნდები")
        self.assertEqual(self.run_testers(), {PSID: "skipped_chat_off"})
        self.assertEqual(self.worker.run_due_bursts(), {PSID: "other_lane"})
        self.assertEqual(self.later(200), {})
        self.assertEqual(self.reply(mid)["status"], "skipped_chat_off")
        self.assertEqual(self.graph.calls, [])


class TurnTests(LaneCase):
    def during(self, act, answer: str = "ძველი პასუხი"):
        def build(call):
            act()
            return ok(answer)(call)
        self.testers_engine.results = [build]

    def test_a_message_during_a_testers_turn_is_answered_together_with_the_first(self):
        def more() -> None:
            self.say("და ზეთიც")
            self.pump()  # stored by the main process only

        self.during(more)
        self.arrive("ხუნდები")
        self.assertEqual(self.run_testers(), {PSID: "skipped_superseded"})
        self.assertEqual(self.run_testers(), {PSID: "sent"})
        self.assertEqual(self.graph.texts(), [TEST_ANSWER])
        self.assertEqual(self.testers_engine.calls[-1]["text"], "ხუნდები\nდა ზეთიც")

    def test_repeated_polls_do_not_restart_the_quiet_window(self):
        self.arrive("ხუნდები")
        self.clock.advance(3)
        self.testers.poll_testers()
        self.assertEqual(self.run_testers(2), {PSID: "sent"})

    def test_the_admins_command_during_a_testers_turn_supersedes_nothing(self):
        self.mark_tester(ADMIN_PSID)
        self.store.threads[ADMIN_PSID]["is_admin"] = True

        def command() -> None:
            self.say("#bot status", psid=ADMIN_PSID)
            self.pump()

        self.during(command, TEST_ANSWER)
        mid = self.arrive("ხუნდები", psid=ADMIN_PSID)
        self.assertEqual(self.run_testers(), {ADMIN_PSID: "sent"})
        self.assertEqual(self.reply(mid, "messenger")["status"], "sent")
        self.assertIn(TEST_ANSWER, self.graph.texts(ADMIN_PSID))

    def test_a_tester_mark_removed_mid_turn_loses_and_doubles_nothing(self):
        def unmark() -> None:
            self.mark_tester(PSID, marked=False)
            self.say("და ზეთიც")
            self.pump()

        self.during(unmark)
        self.arrive("ხუნდები")
        self.assertEqual(self.run_testers(), {PSID: "skipped_superseded"})
        self.assertEqual(self.later(5), {PSID: "sent"})
        self.assertEqual(self.run_testers(), {PSID: "nothing"})
        self.assertEqual(self.graph.texts(), [ANSWER])
        self.assertEqual(self.engine.calls[-1]["text"], "ხუნდები\nდა ზეთიც")

    def test_a_shop_reply_during_a_testers_turn_stays_in_the_chats_memory(self):
        def shop() -> None:
            self.shop("ხვალ ჩამოვა")
            self.pump()

        self.during(shop)
        self.arrive("ხუნდები")
        self.assertEqual(self.run_testers(), {PSID: "skipped_shop_answered"})
        saved = json.dumps(self.state(), ensure_ascii=False)
        self.assertIn("ხვალ ჩამოვა", saved)
        self.assertIn("ხუნდები", saved)
        self.assertEqual(self.graph.texts(), [])

    def test_a_shop_reply_between_testers_turns_reaches_the_next_one(self):
        self.arrive("ხუნდები")
        self.run_testers()
        self.clock.advance(60)
        self.shop("ხვალ ჩამოვა")
        self.pump()
        self.clock.advance(1)
        self.arrive("კარგი, ზეთი?")
        self.assertEqual(self.run_testers(), {PSID: "sent"})
        self.assertIn("ხვალ ჩამოვა",
                      json.dumps(self.testers_engine.calls[-1]["state"], ensure_ascii=False))

    def test_memory_cleared_during_a_testers_turn_sends_nothing(self):
        self.during(lambda: self.store.clear_context(PSID, "boss"))
        self.arrive("ხუნდები")
        self.assertEqual(self.run_testers(), {PSID: "skipped_superseded"})
        self.assertEqual(self.graph.texts(), [])
        self.assertIsNone(self.state())

    def test_a_testers_ai_refusal_never_pauses_the_bot_for_everyone(self):
        self.testers_engine.results = [failure("AUTHENTICATION_ERROR")]
        self.arrive("ხუნდები")
        self.assertEqual(self.run_testers(), {PSID: "fallback_sent"})
        self.assertEqual(self.store.settings_row["bot_paused_reason"], "")
        self.assertNotIn("pause_for_provider", self.store.calls)

    def test_a_dead_token_met_by_testers_is_the_main_workers_to_mark(self):
        self.graph.errors["sender_action"] = [GraphError(401, 190, None, "OAuthException", "x")]
        self.arrive("ხუნდები")
        self.assertEqual(self.run_testers(), {PSID: "failed"})
        self.assertNotIn("mark_token", self.store.calls)
        self.assertEqual(self.store.tokens["page"]["status"], "ok")

    def test_a_failed_read_as_a_turn_begins_leaves_no_attempt_open(self):
        mid = self.arrive("ხუნდები")
        self.store.fail["messages"] = RuntimeError("the database blinked")
        self.assertEqual(self.run_testers(), {PSID: "sent"})
        self.assertEqual(self.reply(mid)["status"], "sent")
        self.assertEqual(self.graph.texts(), [TEST_ANSWER])

    def test_the_testers_worker_runs_no_inbox_jobs_or_recovery(self):
        self.say("ხუნდები")
        self.pump()
        self.store.calls.clear()
        self.testers.poll_testers()
        self.run_testers()
        forbidden = {"claim_inbox", "take_job_requests", "latest_runs", "abandon_stale_replies",
                     "list_threads", "purge"}
        self.assertEqual(forbidden & set(self.store.calls), set())

    def test_a_restarted_testers_worker_answers_only_what_is_waiting(self):
        self.arrive("ხუნდები")
        self.run_testers()
        self.testers._release_lane()
        self.testers = self.make_testers()
        self.testers.poll_testers()
        self.assertEqual(self.run_testers(), {})
        self.clock.advance(60)
        self.arrive("ზეთი")
        self.assertEqual(self.run_testers(), {PSID: "sent"})
        self.assertEqual(self.graph.texts(), [TEST_ANSWER, TEST_ANSWER])

    def test_the_echo_of_a_testers_send_is_not_taken_for_the_shops(self):
        self.arrive("ხუნდები")
        self.store.fail["add_message"] = RuntimeError("the testers' worker could not store it")
        self.run_testers()
        self.shop(TEST_ANSWER, mid="m_bot_1", app_id=None)  # an echo that names no app
        self.pump()
        row = next(row for row in self.store.message_rows if row["mid"] == "m_bot_1")
        self.assertEqual(row["sender"], "bot")

    def test_the_running_testers_worker_takes_the_lock_and_stopping_lets_it_go(self):
        self.testers.start()
        end = time.monotonic() + 5
        while not self.store.lanes()[1] and time.monotonic() < end:
            time.sleep(0.02)
        self.assertEqual(self.store.lanes(), (True, True))
        self.testers.stop(timeout=5)
        self.assertEqual(self.store.lanes(), (True, False))

    def test_a_second_testers_worker_stays_idle(self):
        self.testers.poll_testers()
        second = self.make_testers()
        self.say("ხუნდები")
        self.pump()
        second.poll_testers()
        self.clock.advance(5)
        self.assertEqual(second.run_due_bursts(), {})

    def test_the_testers_entry_point_refuses_to_start_without_its_settings(self):
        with contextlib.redirect_stderr(io.StringIO()) as printed:
            self.assertEqual(messenger_turns.main([], env={}), 2)
        self.assertIn("not started", printed.getvalue())


class FakeConnection:
    def __init__(self, held: bool = True) -> None:
        self.held, self.broken, self.closed = held, False, False

    def execute(self, query, parameters=None):
        if self.broken:
            raise OSError("gone")
        return self

    def fetchone(self):
        return {"held": self.held}

    def close(self) -> None:
        self.closed = True


class ChannelTests(unittest.TestCase):
    def test_the_channel_comes_from_the_unit_and_defaults_to_everyone(self):
        self.assertEqual(channels.channel({"TUZ_CHANNEL": "testers"}), "testers")
        for env in ({}, {"TUZ_CHANNEL": ""}, {"TUZ_CHANNEL": "staging"}):
            self.assertEqual(channels.channel(env), "everyone")

    def test_a_release_is_named_by_its_folder(self):
        sha = "5ca9938dc01d6cf46d1d8226e756f6fbd71476cc"
        self.assertEqual(channels.release_sha(Path(f"/opt/tuz/releases/{sha}/automotive/x.py")),
                         sha)
        self.assertEqual(channels.release_sha(Path("/home/me/tuz/automotive/x.py")), "")

    def test_a_lock_lost_with_its_connection_is_taken_again(self):
        made: list[FakeConnection] = []

        def connect(**_):
            made.append(FakeConnection())
            return made[-1]

        lock = channels.LaneLock(connect, channels.LANE_AWARE)
        self.assertTrue(lock.hold())
        self.assertTrue(lock.hold())
        self.assertEqual(len(made), 1)
        made[0].broken = True
        self.assertFalse(lock.hold())
        self.assertTrue(made[0].closed)
        self.assertTrue(lock.hold())
        self.assertEqual(len(made), 2)

    def test_a_lock_another_process_holds_is_not_ours(self):
        connection = FakeConnection(held=False)
        lock = channels.LaneLock(lambda **_: connection, channels.TESTERS_ALIVE)
        self.assertFalse(lock.hold())
        self.assertTrue(connection.closed)


@unittest.skipUnless(base.ADMIN_URL, "requires disposable PostgreSQL admin URL")
class LaneDatabaseTests(unittest.TestCase):
    """The real MetaStore, as garage_messenger only."""

    # WorkerDatabaseTests' database, roles and helpers, without running its tests again.
    setUpClass = classmethod(base.WorkerDatabaseTests.setUpClass.__func__)
    _drop = classmethod(base.WorkerDatabaseTests._drop.__func__)
    _role = classmethod(base.WorkerDatabaseTests._role.__func__)
    setUp = base.WorkerDatabaseTests.setUp
    sql = base.WorkerDatabaseTests.sql
    deliver = base.WorkerDatabaseTests.deliver
    say = base.WorkerDatabaseTests.say
    burst = base.WorkerDatabaseTests.burst

    def lock(self, key: int) -> channels.LaneLock:
        lock = self.store.lane_lock(key)
        self.addCleanup(lock.release)
        self.assertTrue(lock.hold())
        return lock

    def incoming(self, mid: str, psid: str = PSID) -> None:
        self.store.add_message(psid, mid, "customer", datetime.now(UTC), page_id=PAGE,
                               body="ხუნდები")

    def test_the_locks_are_seen_by_everyone_and_go_with_their_connection(self):
        self.assertEqual(self.store.lanes(), (False, False))
        main = self.lock(channels.LANE_AWARE)
        self.assertEqual(self.store.lanes(), (True, False))
        self.assertFalse(self.store.lane_lock(channels.LANE_AWARE).hold())
        testers = self.lock(channels.TESTERS_ALIVE)
        self.assertEqual(self.store.lanes(), (True, True))
        testers.release()
        self.assertEqual(self.store.lanes(), (True, False))
        # The database ends the session (a restart): the lock is gone, then taken again.
        self.sql("SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory' "
                 "AND classid = %s::bigint::oid AND database = "
                 "(SELECT oid FROM pg_database WHERE datname = current_database())",
                 (channels.LOCK_SPACE,))
        self.assertFalse(main.hold())
        self.assertTrue(main.hold())
        self.assertEqual(self.store.lanes(), (True, False))

    def test_without_a_testers_worker_a_claim_is_a_plain_start(self):
        self.incoming("m1")
        first = self.store.claim_reply("messenger", PSID, "m1", ["m1"])
        self.assertIsInstance(first, int)
        self.assertIsNone(self.store.claim_reply("messenger", PSID, "m1", ["m1"]))
        self.incoming("m2")  # an attempt left pending holds nothing up
        self.assertIsInstance(self.store.claim_reply("messenger", PSID, "m2", ["m2"]), int)

    def test_two_lanes_claiming_together_get_one_attempt(self):
        self.lock(channels.TESTERS_ALIVE)
        for number in range(8):
            psid = f"70000000000{number:05d}"
            self.incoming(f"race{number}", psid)
            barrier = threading.Barrier(2)
            claimed: list = []

            def claim(channel: str, psid=psid, number=number, barrier=barrier,
                      claimed=claimed) -> None:
                barrier.wait(timeout=10)
                claimed.append(self.store.claim_reply(channel, psid, f"race{number}",
                                                      [f"race{number}"]))

            threads = [threading.Thread(target=claim, args=(channel,))
                       for channel in ("messenger", "notice")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)
            self.assertEqual(sum(isinstance(item, int) for item in claimed), 1, claimed)
            self.assertEqual(self.sql("SELECT count(*) FROM garage.messenger_replies "
                                      "WHERE psid = %s", (psid,))[0][0], 1)

    def test_with_two_lanes_a_chat_has_one_attempt_at_a_time(self):
        self.lock(channels.TESTERS_ALIVE)
        self.incoming("m1")
        first = self.store.claim_reply("messenger", PSID, "m1", ["m1"])
        self.incoming("m2")
        self.assertEqual(self.store.claim_reply("messenger", PSID, "m2", ["m1", "m2"]), BUSY)
        self.assertIsNone(self.store.claim_reply("notice", PSID, "m1", ["m1"]))
        self.assertTrue(self.store.attempted(PSID, "m1"))
        self.assertFalse(self.store.attempted(PSID, "m2"))
        self.store.add_sent_mid(first, "m_sent")
        self.assertTrue(self.store.sent_by_bot("m_sent"))
        self.assertFalse(self.store.sent_by_bot("m_other"))
        self.store.finish_reply(first, "skipped_superseded")
        self.assertIsInstance(self.store.claim_reply("messenger", PSID, "m2", ["m1", "m2"]), int)
        # Words the page answered meanwhile are not claimed.
        self.incoming("m3")
        self.sql("UPDATE garage.messenger_replies SET status = 'sent' WHERE status = 'pending'")
        self.store.add_message(PSID, "shop1", "shop",
                               datetime.now(UTC) + timedelta(seconds=1), page_id=PAGE)
        self.assertEqual(self.store.claim_reply("messenger", PSID, "m3", ["m3"]), BUSY)

    def test_a_state_saved_by_the_other_lane_is_not_overwritten(self):
        self.incoming("m1")
        seen = self.store.get_thread(PSID, with_state=True)["engine_state_at"]
        self.assertTrue(self.store.save_engine_state(PSID, {"a": 1}, state_at=seen))
        self.assertFalse(self.store.save_engine_state(PSID, {"b": 2}, state_at=seen))
        self.assertEqual(self.store.get_thread(PSID, with_state=True)["engine_state"], {"a": 1})

    def test_both_workers_on_one_database_answer_each_message_once(self):
        testers_engine = TestersEngine()
        testers = TurnsWorker(self.ctx, testers_engine)
        self.assertTrue(self.worker._hold_lane())
        self.addCleanup(self.worker._release_lane)
        self.addCleanup(testers._release_lane)
        self.say("Camry 2015 ხუნდები")
        self.say("ზეთი", psid=OTHER)
        self.worker.poll_inbox()
        self.assertIsNotNone(self.site.set_tester(PSID, True, "cli"))
        testers.poll_testers()
        self.assertEqual(self.burst(), {PSID: "other_lane", OTHER: "sent"})
        self.assertEqual(testers.run_due_bursts(), {PSID: "sent"})
        self.ticks[0] += 20
        self.assertEqual(self.worker.run_due_bursts(), {PSID: "nothing"})
        replies = self.sql("SELECT psid, status FROM garage.messenger_replies "
                           "WHERE channel = 'messenger' ORDER BY psid")
        self.assertEqual([tuple(row) for row in replies], [(PSID, "sent"), (OTHER, "sent")])
        self.assertEqual([call["text"] for call in testers_engine.calls], ["Camry 2015 ხუნდები"])
        self.assertEqual([call["text"] for call in self.engine.calls], ["ზეთი"])


if __name__ == "__main__":
    unittest.main()
