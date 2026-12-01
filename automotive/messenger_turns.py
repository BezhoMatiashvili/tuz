"""The testers' Messenger worker: ``python -m automotive.messenger_turns`` (channels.py).

It runs a newer release beside ``automotive.messenger_worker`` and only answers the chats marked
as testers. The main worker keeps everything else: the webhook inbox, echoes, comments, the
``#bot`` commands, catch-up, the jobs and the purge. So this process never reads the inbox; it
looks every second for what testers wrote, and answers it with its own engine under the same
switches, limits and send checks.

A module of its own: a release from before channels has none, so it cannot start here as a second
full worker. Nothing it meets stops the bot for everyone (the AI account's refusal and a dead
token are the main worker's to act on).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

from automotive import channels, messenger_worker
from automotive.messenger_worker import (
    BUSY_RETRY_SECONDS,
    MessengerWorker,
    _Burst,
    _error_code,
    _joined,
    _Later,
    command_of,
)
from automotive.meta_store import ANY_CONTEXT, mask_psid

LOGGER = logging.getLogger(__name__)

POLL_SECONDS = 1.0


class TurnsWorker(MessengerWorker):
    """A ``MessengerWorker`` that runs turns for testers' chats and nothing else."""

    lane = channels.TESTERS
    lane_key = channels.TESTERS_ALIVE

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Each tester chat's unanswered mids already scheduled, so that a poll does not restart
        # the chat's quiet window.
        self._known: dict[str, set[str]] = {}
        # Each tester chat's last_customer_at when it was last read: an idle chat costs nothing.
        self._read_at: dict[str, Any] = {}
        self._poll_lock = threading.Lock()
        self._turn_after: dict[str, int] = {}  # the newest message id when a turn began

    def start(self) -> None:
        if self._threads:
            raise RuntimeError("The worker is already running")
        self._stop.clear()
        self._turns = ThreadPoolExecutor(self.concurrent_turns,
                                         thread_name_prefix="messenger-turn")
        for name, target in (("messenger-testers", self._testers_loop),
                             ("messenger-bursts", self._scheduler_loop)):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)

    def _testers_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_testers()
            except Exception as error:
                LOGGER.warning("messenger_testers_poll_failed error=%s", _error_code(error))
                self._release_lane()  # while this cannot read the chats, the main worker answers
            self._stop.wait(POLL_SECONDS)

    def poll_testers(self) -> None:
        """Hold the testers' lock while the engine can answer, and schedule what testers wrote.
        Does nothing until a main worker that leaves testers' chats runs."""
        if getattr(self.engine, "ready", True) is False:
            return
        # The lock is this process's own: a second copy started by mistake stays idle.
        if not self._hold_lane() or not all(self._lanes()):
            return
        settings = self.store.settings()
        oldest = self.ctx.now() - timedelta(
            minutes=int(settings.get("max_reply_age_minutes") or 1440))
        testers = self.store.testers()
        current = {chat["psid"] for chat in testers}
        with self._poll_lock:
            self._known = {psid: mids for psid, mids in self._known.items() if psid in current}
        self._read_at = {psid: at for psid, at in self._read_at.items() if psid in current}
        for chat in testers:
            psid, last = chat["psid"], chat.get("last_customer_at")
            if last is not None and last >= oldest and self._read_at.get(psid) != last:
                self._poll_chat(psid)
                self._read_at[psid] = last

    def _poll_chat(self, psid: str) -> None:
        """``_arrived`` once for each unanswered message of the chat not scheduled yet."""
        with self._poll_lock:
            rows = self.store.unanswered_customer_messages(
                psid, ignore_app_ids=self.ignore_app_ids)
            known = self._known.get(psid, set())
            fresh = [row for row in rows if row["mid"] not in known]
            if fresh:
                thread = self.store.get_thread(psid)
                if thread and thread.get("is_admin"):
                    # The admin's commands are the main worker's; they never supersede a turn.
                    fresh = [row for row in fresh if command_of(row.get("body")) is None]
                for row in fresh:
                    self._arrived(psid, row["mid"])
            self._known[psid] = {row["mid"] for row in rows}

    def _route(self, thread: Mapping[str, Any], newest: Mapping[str, Any]) -> str | None:
        if not thread.get("bot_tester"):
            return "other_lane"
        if not all(self._lanes()):  # the main worker is restarting: look again, drop nothing
            raise _Later(BUSY_RETRY_SECONDS, "other_lane")
        return None

    def _may_send(self, burst: _Burst) -> str | None:
        if burst.checked:
            self._poll_chat(burst.psid)  # a message the main worker stored supersedes the reply
        return super()._may_send(burst)

    def _answer(self, burst: _Burst, reply_id: int, settings: Mapping[str, Any]) -> str:
        # The reply attempt is open: nothing here may fail before the base method, which closes
        # it, takes over. Without this read only the shop's words of this turn are not folded in.
        try:
            self._turn_after[burst.psid] = max(
                (row["message_id"] for row in self.store.messages(burst.psid, 50)), default=0)
        except Exception as error:
            LOGGER.warning("messenger_turn_mark_failed psid=%s error=%s",
                           mask_psid(burst.psid), _error_code(error))
        return super()._answer(burst, reply_id, settings)

    def _settle(self, psid: str, saving: tuple[dict, dict] | None, state: dict,
                channel: dict, cleared_at: Any = ANY_CONTEXT) -> None:
        after = self._turn_after.pop(psid, None)
        # With nothing to save, what the main worker wrote meanwhile stands as it is.
        if saving is not None and after is not None:
            self._queue_shop_words(psid, after)
        super()._settle(psid, saving, state, channel, cleared_at)

    def _queue_shop_words(self, psid: str, after: int) -> None:
        """The shop's words the main worker stored while this turn ran go on top of the turn's
        state, as an echo during a turn does in one process."""
        try:
            rows = self.store.messages(psid, 50)
        except Exception as error:
            LOGGER.warning("messenger_shop_words_unreadable psid=%s error=%s", mask_psid(psid),
                           _error_code(error))
            return
        said: list[dict] = []
        words = []
        for row in rows:  # oldest first
            if row["message_id"] <= after:
                continue
            if row["sender"] == "customer":
                said.append(row)
            elif row["sender"] == "shop" and row.get("app_id") not in self.ignore_app_ids:
                words.append((str(row.get("body") or ""), _joined(said)))
                said = []
        with self._state_lock(psid):
            queue = self._active.get(psid)
            if queue is not None:
                queue.extend(words)


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    """The settings of ``automotive.messenger_worker``, with the testers' own data folder."""
    return messenger_worker.main(argv, env=env, worker_class=TurnsWorker)


if __name__ == "__main__":
    raise SystemExit(main())
