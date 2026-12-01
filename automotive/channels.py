"""Two release channels on one server, ``everyone`` and ``testers``, and who answers a chat.

The testers' copy runs the Messenger code of another release against the same database. Which copy
answers a tester's chat is settled by two PostgreSQL session advisory locks, so no setting and no
schema changes when the testers' copy starts, stops or dies:

* ``LANE_AWARE`` is held by the main worker: it leaves testers' chats to the testers' worker. A
  release from before channels never holds it, so the testers' worker then stays idle.
* ``TESTERS_ALIVE`` is held by the testers' worker while it can answer.

A lock goes with its connection, so a killed process frees it at once. The locks only decide who
should answer; ``MetaStore.claim_reply`` sees to it that a message is answered once. Without a
testers' worker every message is handled as before channels.

``PROTOCOL`` is part of both keys: copies that share the work differently never see each other's
locks, and each behaves as if it were alone. Raise it with any change to that sharing.
"""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

PROTOCOL = 1
EVERYONE = "everyone"
TESTERS = "testers"
# The two-integer form of the advisory locks, which never meets the single-bigint keys others use.
LOCK_SPACE = 0x74757A  # "tuz"
LANE_AWARE = PROTOCOL * 10 + 1
TESTERS_ALIVE = PROTOCOL * 10 + 2
_COMMIT = re.compile(r"[0-9a-f]{40}")


def channel(env: Mapping[str, str] | None = None) -> str:
    """This process's channel: ``TUZ_CHANNEL=testers`` on the testers' units, else everyone."""
    value = (os.environ if env is None else env).get("TUZ_CHANNEL", "")
    return TESTERS if value.strip() == TESTERS else EVERYONE


def release_sha(source: Path | None = None) -> str:
    """The commit this code was released as (the server unpacks each release into a folder named
    by it); "" outside a release."""
    name = (source or Path(__file__).resolve()).parents[1].name
    return name if _COMMIT.fullmatch(name) else ""


class LaneLock:
    """One advisory lock, held on a connection of its own for as long as the process wants it.
    ``connect`` is ``MetaDatabase.connect``."""

    def __init__(self, connect: Callable[..., Any], key: int) -> None:
        self._connect = connect
        self.key = key
        self._connection: Any = None

    def hold(self) -> bool:
        """Take the lock, or check it is still held. False while another process has it, or the
        database is away; the next call tries again."""
        try:
            if self._connection is not None:
                self._connection.execute("SELECT 1")
                return True
            connection = self._connect(autocommit=True)
            row = connection.execute("SELECT pg_try_advisory_lock(%s::int, %s::int) AS held",
                                     (LOCK_SPACE, self.key)).fetchone()
            if not row["held"]:
                connection.close()
                return False
            self._connection = connection
            return True
        except Exception:
            self.release()
            return False

    def release(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            with contextlib.suppress(Exception):
                connection.close()
