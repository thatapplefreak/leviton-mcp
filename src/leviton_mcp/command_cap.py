"""The command cap: a loose limit that stops a runaway loop of commands, and nothing else.

At most 30 commands in any rolling 60 seconds, for the whole server process, held in
memory (a restart clears it). A command counts once however many devices it covers.
No daily cap and no cooldown: a command is allowed again as soon as the window has
room. Normal use never reaches it.
"""

from __future__ import annotations

import math
from collections import deque
from datetime import datetime, timedelta

from leviton_mcp import errors
from leviton_mcp.errors import HomeError
from leviton_mcp.times import Clock

LIMIT = 30
WINDOW = timedelta(seconds=60)


class CommandCap:
    def __init__(self, clock: Clock, limit: int = LIMIT, window: timedelta = WINDOW) -> None:
        self._clock = clock
        self._limit = limit
        self._window = window
        self._sent: deque[datetime] = deque()

    def _prune(self, now: datetime) -> None:
        while self._sent and now - self._sent[0] >= self._window:
            self._sent.popleft()

    def check(self) -> None:
        """Raise ``COMMAND_LIMIT`` if the window is full. Nothing is recorded."""
        now = self._clock()
        self._prune(now)
        if len(self._sent) < self._limit:
            return
        wait = (self._sent[0] + self._window - now).total_seconds()
        seconds = max(1, math.ceil(wait))
        raise HomeError(
            errors.COMMAND_LIMIT,
            f"{self._limit} commands were sent in the last minute. The server treats that "
            "as a runaway loop and sent nothing. The next command can be sent in "
            f"{seconds} second{'' if seconds == 1 else 's'}. Tell the owner rather than "
            "retrying.",
        )

    def record(self) -> None:
        """Count one command, when it is about to send."""
        now = self._clock()
        self._prune(now)
        self._sent.append(now)
