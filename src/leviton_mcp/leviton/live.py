"""The live connection to My Leviton: the websocket that carries each device's own message.

In this step it is opened by a command and closed when the command ends; the always-on
connection of step 3 is meant to offer the same operations (open and watch these
devices, the messages for a device since a moment, close).

Like the HTTP client, it is guarded: a check before every outgoing message refuses
anything but the two confirmed kinds (``research/API.md``, "Live updates"):

- the sign-in, once, first: ``{"token": <the whole login response>}``;
- after the "ready" status, a subscription to one switch:
  ``{"type": "subscribe", "subscription": {"modelName": "IotSwitch", "modelId": <n>}}``.

It never subscribes to a panel, breaker or current transformer and never sends
``unsubscribe`` (never sent in testing): it closes instead. It never logs the content
of a message: the sign-in holds the token and the account's email.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any, Protocol

from leviton_mcp import errors
from leviton_mcp.errors import HomeError

_LOGGER = logging.getLogger(__name__)

LIVE_URL = "wss://socket.cloud.leviton.com"  # the native socket the confirmed test used
CLOSE_TIMEOUT = 2.0


class Socket(Protocol):
    """The part of a websocket connection this code uses."""

    async def send(self, message: str) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def close(self) -> None: ...


SocketOpener = Callable[[str], Awaitable[Socket]]


async def open_websocket(url: str) -> Socket:
    """Open a real websocket. Tests replace this with a fake."""
    from websockets.asyncio.client import connect  # imported late: only commands need it

    # No proxy from the environment, as the HTTP client trusts none; the caller's
    # timeout bounds the opening.
    return await connect(url, proxy=None, open_timeout=None, close_timeout=CLOSE_TIMEOUT)


def _refuse() -> HomeError:
    _LOGGER.error("Refused to send an unconfirmed live connection message")
    return HomeError(
        errors.INTERNAL,
        "The server refused to send a live connection message that is not on its confirmed list.",
    )


class LiveConnection:
    """One live connection, opened for the switches a command is about to send to."""

    def __init__(self, opener: SocketOpener, login_response: Mapping[str, Any]) -> None:
        self._opener = opener
        self._login = dict(login_response)
        self._socket: Socket | None = None
        self._reader: asyncio.Task[None] | None = None
        self._signed_in = False
        self._ready = asyncio.Event()
        self._arrived = asyncio.Event()
        self._ended = False
        self.ended_at: float | None = None  # loop time the connection ended, once it has
        # Notifications in arrival order, with the loop time they arrived.
        self._messages: list[tuple[float, Any]] = []

    @property
    def open(self) -> bool:
        return self._ready.is_set() and not self._ended

    async def open_and_watch(
        self, switch_ids: Iterable[int], *, ready_timeout: float, settle: float
    ) -> bool:
        """Connect, sign in, wait for "ready" and subscribe to each switch, all within
        *ready_timeout*, then wait *settle* seconds (no subscription is acknowledged).

        False, and closed, if any part fails or takes too long, including a message the
        guard refuses: the command carries on without it. Closed and re-raised if the
        command is cancelled meanwhile.
        """
        try:
            async with asyncio.timeout(ready_timeout):
                self._socket = await self._opener(LIVE_URL)
                self._reader = asyncio.create_task(self._read())
                await self._send({"token": self._login})
                waiting = asyncio.create_task(self._ready.wait())
                try:
                    await asyncio.wait({waiting, self._reader}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    waiting.cancel()
                if not self.open:
                    raise ConnectionError("closed before ready")
                for switch_id in switch_ids:
                    await self._send(
                        {
                            "type": "subscribe",
                            "subscription": {"modelName": "IotSwitch", "modelId": switch_id},
                        }
                    )
            await asyncio.sleep(settle)
        except asyncio.CancelledError:
            await self.close()
            raise
        except Exception as exc:  # any failure to connect: carry on without it
            _LOGGER.warning("The live connection could not be opened (%s)", type(exc).__name__)
            await self.close()
            return False
        if not self.open:
            await self.close()
            return False
        return True

    def mark(self) -> int:
        """A moment: messages that arrive after it are "since" it."""
        return len(self._messages)

    def now(self) -> float:
        return asyncio.get_running_loop().time()

    def messages_since(self, mark: int, until: float) -> list[Any]:
        """The notifications that arrived after *mark* and by loop time *until*."""
        return [n for at, n in self._messages[mark:] if at <= until]

    async def wait_for_message(self, seen: int, seconds: float) -> None:
        """Return when a notification beyond the first *seen* has arrived, the
        connection has ended, or *seconds* have passed."""
        if seconds <= 0 or self._ended or len(self._messages) > seen:
            return
        self._arrived.clear()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await self._arrived.wait()

    async def close(self) -> None:
        """Stop the reader and close the socket. Safe to call more than once, and the
        socket is closed even if this task is cancelled while the reader stops."""
        reader, self._reader = self._reader, None
        socket, self._socket = self._socket, None
        self._end()
        try:
            if reader is not None:
                reader.cancel()
                await asyncio.wait({reader})
        finally:
            if socket is not None:
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(CLOSE_TIMEOUT):
                        await socket.close()

    def _end(self) -> None:
        if not self._ended:
            self._ended = True
            self.ended_at = self.now()
        self._arrived.set()

    def _check(self, message: Any) -> None:
        """Raise unless *message* is the sign-in (first) or a switch subscription
        (after ready)."""
        if not self._signed_in:
            if message != {"token": self._login}:
                raise _refuse()
            return
        if not self._ready.is_set() or not isinstance(message, dict):
            raise _refuse()
        subscription = message.get("subscription")
        if (
            set(message) != {"type", "subscription"}
            or message["type"] != "subscribe"
            or not isinstance(subscription, dict)
            or set(subscription) != {"modelName", "modelId"}
            or subscription["modelName"] != "IotSwitch"
            or type(subscription["modelId"]) is not int
        ):
            raise _refuse()

    async def _send(self, message: Mapping[str, Any]) -> None:
        self._check(message)
        if self._socket is None:
            raise ConnectionError("not connected")
        await self._socket.send(json.dumps(message))
        self._signed_in = True

    async def _read(self) -> None:
        """Take in messages until the connection ends. Anything not understood is
        ignored; nothing received is logged."""
        try:
            while self._socket is not None:
                raw = await self._socket.recv()
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                kind = message.get("type")
                if kind == "status" and message.get("status") == "ready":
                    self._ready.set()
                elif kind == "notification" and isinstance(message.get("notification"), dict):
                    self._messages.append((self.now(), message["notification"]))
                    self._arrived.set()
        except asyncio.CancelledError:
            raise
        except Exception:  # the connection ended
            _LOGGER.info("The live connection ended")
        finally:
            self._end()
