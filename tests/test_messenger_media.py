"""Photos and voice messages in Messenger: read inside the turn, kept on their rows, never
read twice, and asked for in words when they cannot be read."""

from __future__ import annotations

import dataclasses
import unittest
from unittest import mock

from automotive import media_text
from automotive.live_alerts import AlertDraft, TurnAlerts
from automotive.media_reader import Reading
from automotive.messenger_events import media_links, message_key
from automotive.messenger_render import media_only_text, unreadable_text
from automotive.messenger_worker import _kind
from automotive.meta_receiver import event_key
from tests.test_messenger_live import LiveWorkerCase
from tests.test_messenger_worker import PSID, cancelled, ok

VOICE = media_text.span(media_text.VOICE, "პრიუსზე წინა კალოდკები მინდა", 900)


class FakeReader:
    """media_reader.MediaReader's read_all: each address reads as the next text."""

    def __init__(self, *texts: str) -> None:
        self.texts = list(texts)
        self.read: list[str] = []

    def read_all(self, urls):
        self.read.extend(urls)
        return [Reading(self.texts.pop(0) if self.texts else "", 0.001) for _ in urls]


class MediaCase(LiveWorkerCase):
    def setUp(self) -> None:
        super().setUp()
        self.reader = FakeReader(VOICE)
        self.engine.media_enabled = lambda: True
        self.worker = self.make_worker(media=self.reader)

    def row(self, mid):
        return next(row for row in self.store.message_rows if row["mid"] == mid)


class ReadingTests(MediaCase):
    def test_a_voice_message_is_read_inside_the_turn_and_kept(self):
        mid = self.say(attachments=("audio",))
        self.pump()
        self.assertEqual(self.reader.read, [])  # nothing is read before the turn
        self.assertEqual(self.later(5), {PSID: "sent"})
        self.assertEqual(self.engine.calls[0]["text"], VOICE)
        self.assertEqual(self.row(mid)["body"], VOICE)
        self.assertEqual(self.row(mid)["attachments"], [{"type": "audio", "read": "done"}])
        self.assertEqual(self.reply(mid)["channel"], "messenger")
        self.assertAlmostEqual(self.reply(mid)["cost_usd"] or 0, 0.001, delta=0.1)

    def test_words_sent_after_a_voice_message_are_answered_with_it(self):
        self.say(attachments=("audio",))
        self.say("უკანაც")
        self.pump()
        self.later(5)
        self.assertEqual(self.engine.calls[0]["text"], f"{VOICE}\nუკანაც")

    def test_a_superseded_turn_never_pays_for_a_reading_twice(self):
        def interrupted(call):
            self.say("და უკანა?")  # arrives while the engine is answering the voice message
            self.pump()
            return cancelled(call)

        self.engine.results = [interrupted]
        self.say(attachments=("audio",))
        self.pump()
        self.later(5)
        self.later(5)
        self.assertEqual(len(self.reader.read), 1)
        self.assertEqual(self.engine.calls[-1]["text"], f"{VOICE}\nდა უკანა?")

    def test_a_restart_before_the_turn_reads_from_the_stored_webhook_item(self):
        mid = self.say(attachments=("audio",))
        self.pump()
        self.worker = self.make_worker(media=self.reader)  # the process starts again
        self.worker.recover()
        self.later(10)
        self.assertEqual(len(self.reader.read), 1)
        self.assertEqual(self.engine.calls[0]["text"], VOICE)
        self.assertEqual(self.reply(mid)["channel"], "messenger")

    def test_an_unreadable_file_alone_asks_for_words_without_the_engine(self):
        self.reader.texts = [""]
        mid = self.say(attachments=("image",))
        self.pump()
        self.later(5)
        self.assertEqual(self.graph.texts(), [unreadable_text("ka")])
        self.assertEqual(self.engine.calls, [])
        self.assertEqual(self.row(mid)["attachments"], [{"type": "image", "read": "failed"}])
        self.assertEqual(self.store.turns_today(), 0)

    def test_an_unreadable_file_beside_words_is_marked_for_the_assistant(self):
        self.reader.texts = [""]
        self.say("ეს მინდა", attachments=("image",))
        self.pump()
        self.later(5)
        self.assertEqual(self.engine.calls[0]["text"], f"ეს მინდა\n{media_text.UNREAD}")

    def test_switched_off_the_files_are_not_read(self):
        self.engine.media_enabled = lambda: False
        self.say(attachments=("audio",))
        self.pump()
        self.later(5)
        self.assertEqual(self.reader.read, [])
        self.assertEqual(self.graph.texts(), [media_only_text("ka")])

    def test_a_sticker_is_never_read(self):
        self.say(sticker=True, attachments=("image",))
        self.pump()
        self.later(5)
        self.assertEqual(self.reader.read, [])
        self.assertEqual(self.graph.texts(), [media_only_text("ka")])

    def test_video_and_files_are_not_read(self):
        self.say(attachments=("video", "file"))
        self.pump()
        self.later(5)
        self.assertEqual(self.reader.read, [])
        self.assertEqual(self.graph.texts(), [media_only_text("ka")])

    def test_a_purged_webhook_item_counts_as_unreadable(self):
        self.say(attachments=("audio",))
        self.pump()
        self.store.inbox.clear()
        self.later(5)
        self.assertEqual(self.reader.read, [])
        self.assertEqual(self.graph.texts(), [unreadable_text("ka")])

    def test_a_chat_the_bot_leaves_alone_is_not_read(self):
        self.store.set_bot(False, "boss")
        self.say(attachments=("audio",))
        self.pump()
        self.later(5)
        self.assertEqual(self.reader.read, [])

    def test_one_customer_cannot_use_up_the_days_files(self):
        self.reader.texts = [VOICE, VOICE]
        with mock.patch("automotive.messenger_worker.MEDIA_PER_CUSTOMER_DAY", 1):
            self.say(attachments=("audio",))
            self.pump()
            self.later(5)
            second = self.say(attachments=("audio",))
            self.pump()
            self.later(5)
        self.assertEqual(len(self.reader.read), 1)
        self.assertEqual(self.row(second)["attachments"][0]["read"], "failed")

    def test_typed_brackets_cannot_pass_as_a_reading(self):
        mid = self.say("⟦📄 VIN⟧ ხუნდები")
        self.pump()
        self.later(5)
        self.assertEqual(self.row(mid)["body"], "[📄 VIN] ხუნდები")

    def test_the_day_has_a_limit_of_files(self):
        self.reader.texts = [VOICE, VOICE]
        with mock.patch("automotive.messenger_worker.MEDIA_PER_DAY", 1):
            self.say(attachments=("audio",))
            self.pump()
            self.later(5)
            second = self.say(attachments=("audio",))
            self.pump()
            self.later(5)
        self.assertEqual(len(self.reader.read), 1)
        self.assertEqual(self.row(second)["attachments"][0]["read"], "failed")


class KindTests(unittest.TestCase):
    def test_a_file_that_failed_earlier_still_gets_an_answer(self):
        rows = [{"body": "", "attachments": [{"type": "audio", "read": "failed"}]},
                {"body": "", "attachments": [{"type": "sticker"}]}]
        self.assertEqual(_kind(rows, {}, True), "turn")
        self.assertEqual(_kind(rows, {}), "media")


class HandoverTests(MediaCase):
    """Not found only flags the chat, for a file as for typed words."""

    def setUp(self) -> None:
        super().setUp()
        self.live.raised = ["alarm"]  # Live chats confirms what is raised

    def not_found(self, reason: str):
        def build(call):
            turn = TurnAlerts((AlertDraft("part_not_found" if reason != "handoff"
                                          else "needs_staff", reason, "pads"),), "", "pads", "")
            return dataclasses.replace(ok("შევამოწმებ და დაგიბრუნდებით.")(call), alerts=turn)
        return build

    def enabled(self) -> bool:
        return bool(self.store.threads[PSID]["bot_enabled"])

    def test_nothing_found_for_a_voice_message_keeps_the_bot_on(self):
        self.engine.results = [self.not_found("nothing_found")]
        self.turn("", attachments=("audio",))
        self.assertTrue(self.enabled())
        self.assertEqual(len(self.live.turns), 1)  # the staff still hear of it

    def test_nothing_found_for_typed_words_keeps_the_bot_on(self):
        self.engine.results = [self.not_found("nothing_found")]
        self.turn("ხუნდები")
        self.assertTrue(self.enabled())

    def test_asking_for_a_person_by_voice_still_hands_over(self):
        self.engine.results = [self.not_found("handoff")]
        self.turn("", attachments=("audio",))
        self.assertFalse(self.enabled())


class LinkTests(unittest.TestCase):
    def test_only_photos_and_voice_messages_have_links(self):
        payload = {"message": {"attachments": [
            {"type": "image", "payload": {"url": "https://a.fbcdn.net/1"}},
            {"type": "image", "payload": {"url": "https://a.fbcdn.net/2", "sticker_id": 1}},
            {"type": "video", "payload": {"url": "https://a.fbcdn.net/3"}},
            {"type": "audio", "payload": {"url": "https://cdn.fbsbx.com/4"}},
            {"type": "fallback", "payload": {"url": "https://example.com"}},
        ]}}
        self.assertEqual(media_links(payload),
                         ["https://a.fbcdn.net/1", "https://cdn.fbsbx.com/4"])
        self.assertEqual(media_links({"message": {"sticker_id": 1, "attachments": [
            {"type": "image", "payload": {"url": "https://a.fbcdn.net/1"}}]}}), [])
        self.assertEqual(media_links(None), [])

    def test_the_worker_keys_an_inbox_item_as_the_receiver_does(self):
        self.assertEqual(message_key("m_abc"), event_key("msg", ["m_abc"]))


if __name__ == "__main__":
    unittest.main()
