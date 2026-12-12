"""The live connection to My Leviton: the websocket the recorder keeps open.

Only the recording process opens it. Every outgoing frame goes through one guard that
lets through only the two confirmed messages (``research/API.md``, "Live updates"):

- the sign-in, once, as the first frame: ``{"token": <the whole login response>}``;
- after the "ready" status, a subscription to one switch whose key was in the latest
  home read, at most once per switch per connection:
  ``{"type": "subscribe", "subscription": {"modelName": "IotSwitch", "modelId": <n>}}``.

Nothing else is ever sent: no ``unsubscribe`` (the connection is closed instead), no
other model, no answer to anything the service sends, and no client pings (the
library's automatic ping is off; only the protocol's own close handshake and its
mandatory replies to the service's pings go out). A frame the guard refuses is not
sent: the connection is closed and the feed ends with ``refused_message``.

Nothing received is logged, and neither is the sign-in (it holds the token and the
account's email): log lines carry counts, reason words and close codes only.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import logging
import math
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol

from leviton_mcp.brand import (
    Alive,
    Control,
    Device,
    EndReason,
    LiveFeedEnded,
    LiveFeedRefused,
    LiveFeedUnavailable,
    Observation,
    Source,
)
from leviton_mcp.errors import HomeError
from leviton_mcp.journal import LIFE, CommandJournal, JournalEntry
from leviton_mcp.leviton.levels import speed_of
from leviton_mcp.times import Clock

if TYPE_CHECKING:
    from leviton_mcp.leviton.adapter import Timings
    from leviton_mcp.leviton.session import MyLevitonSession

_LOGGER = logging.getLogger(__name__)

LIVE_URL = "wss://socket.cloud.leviton.com"  # the native socket the confirmed tests used
MAX_FRAME = 1 << 20  # 1 MiB: a larger frame ends the connection
CLOSE_TIMEOUT = 2.0
MODEL = "IotSwitch"  # the only model ever subscribed to
MATCH_WINDOW = timedelta(seconds=10)  # a journal entry this recent can explain an echo


class Socket(Protocol):
    """The part of a websocket connection this code uses."""

    async def send(self, message: str) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def close(self) -> None: ...


SocketOpener = Callable[[str], Awaitable[Socket]]


async def open_websocket(url: str) -> Socket:
    """Open a real websocket. Tests replace this with a fake; only the recorder calls it."""
    from websockets.asyncio.client import connect  # imported late: only the recorder needs it

    # No proxy from the environment (the HTTP client trusts none either), no automatic
    # pings, no extra headers. The caller's own limit bounds the opening.
    return await connect(
        url,
        proxy=None,
        open_timeout=None,
        ping_interval=None,
        close_timeout=CLOSE_TIMEOUT,
        max_size=MAX_FRAME,
    )


class Refused(Exception):  # noqa: N818
    """The guard refused a frame."""


def subscription(model_id: int) -> dict[str, Any]:
    return {"type": "subscribe", "subscription": {"modelName": MODEL, "modelId": model_id}}


class LiveGuard:
    """Checks every outgoing frame against the confirmed protocol and this connection's
    phase. ``check`` raises ``Refused`` for anything else and notes what it lets
    through."""

    def __init__(self, login_response: Mapping[str, Any]) -> None:
        self._login = dict(login_response)
        self._signed_in = False
        self._ready = False
        self._allowed: set[int] = set()  # keys from the latest home read
        self._subscribed: set[int] = set()

    def ready(self) -> None:
        self._ready = True

    def allow(self, model_ids: Iterable[int]) -> None:
        self._allowed = set(model_ids)

    def check(self, message: Any) -> None:
        if not self._signed_in:
            if not isinstance(message, dict) or message != {"token": self._login}:
                raise Refused
            self._signed_in = True
            return
        if not self._ready or not isinstance(message, dict):
            raise Refused
        inner = message.get("subscription")
        if (
            set(message) != {"type", "subscription"}
            or message["type"] != "subscribe"
            or not isinstance(inner, dict)
            or set(inner) != {"modelName", "modelId"}
            or inner["modelName"] != MODEL
            or type(inner["modelId"]) is not int
        ):
            raise Refused
        model_id = inner["modelId"]
        if model_id <= 0 or model_id not in self._allowed or model_id in self._subscribed:
            raise Refused
        self._subscribed.add(model_id)

    @property
    def subscribed(self) -> frozenset[int]:
        return frozenset(self._subscribed)


def model_id(key: str) -> int | None:
    """The switch ID for a device key, when it is a positive whole number."""
    if key.isascii() and key.isdigit() and int(key) > 0:
        return int(key)
    return None


@dataclass
class _Counts:
    unreadable: int = 0  # text that is not a JSON object, or a notification not understood
    other_models: int = 0
    bad_values: int = 0  # a power, brightness or occupancy value that is not usable


_END = object()
# What a notification showed: key, on, brightness, speed, speed exact, occupied, the raw
# brightness value, and whether it carried the cloud client marker.
_Seen = tuple[str, bool | None, int | None, Any, bool, bool | None, int | None, bool]


class LevitonFeed:
    """One open live connection. Implements ``brand.LiveFeed``."""

    def __init__(
        self,
        socket: Socket,
        guard: LiveGuard,
        *,
        session: MyLevitonSession,
        journal: CommandJournal | None,
        consumed: set[JournalEntry],
        clock: Clock,
        timings: Timings,
        token: str,
    ) -> None:
        self._socket = socket
        self._guard = guard
        self._session = session
        self._journal = journal
        self._consumed = consumed
        self._clock = clock
        self._timings = timings
        self._token = token
        self._controls: dict[str, Control] = {}
        self._items: collections.deque[Any] = collections.deque()
        self._arrived = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._reason: EndReason | None = None
        self._closed = False
        self._counts = _Counts()
        self.devices_not_monitored = 0

    # --- opening ---------------------------------------------------------------------

    async def sign_in_and_wait_ready(self, login_response: Mapping[str, Any]) -> None:
        """Send the sign-in and read until "ready". Raises ``LiveFeedRefused`` for
        "unauthorized", ``LiveFeedUnavailable`` for a close before ready."""
        await self._send({"token": dict(login_response)})
        while True:
            try:
                raw = await self._socket.recv()
            except Exception as exc:
                _log_close(exc, "before it was ready")
                raise LiveFeedUnavailable from None
            message = _parse(raw)
            if message is None or message.get("type") != "status":
                continue
            status = message.get("status")
            if status == "ready":
                self._guard.ready()
                return
            if status == "unauthorized":
                _LOGGER.warning("The live connection's sign-in was refused")
                raise LiveFeedRefused

    def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._read(), name="live-read"),
            asyncio.create_task(self._check_token(), name="live-token-check"),
        ]
        for task in self._tasks:
            task.add_done_callback(self._task_ended)

    def _task_ended(self, task: asyncio.Task[None]) -> None:
        """A safeguard: if either task stops for any reason while the feed is open, the
        feed ends, so a window never outlives the code that proves it."""
        if self._reason is not None:
            return
        problem = None if task.cancelled() else task.exception()
        _LOGGER.error("A live connection task stopped (%s); closing",
                      type(problem).__name__ if problem else "no error")  # fmt: skip
        self._end("connection_lost")

    # --- brand.LiveFeed ------------------------------------------------------------------

    @property
    def open(self) -> bool:
        return self._reason is None and not self._closed

    def __aiter__(self) -> LevitonFeed:
        return self

    async def __anext__(self) -> Alive | Observation:
        while not self._items:
            self._arrived.clear()
            await self._arrived.wait()
        item = self._items[0]
        if item is _END:
            raise LiveFeedEnded(self._reason or "connection_lost")
        return self._items.popleft()

    def pending(self) -> list[Alive | Observation]:
        taken = []
        while self._items and self._items[0] is not _END:
            taken.append(self._items.popleft())
        return taken

    async def subscribe(self, devices: Sequence[Device]) -> None:
        """Subscribe to every device in *devices* with a whole-number key that is not
        subscribed yet. *devices* is the latest home read: only its keys may be
        subscribed, and only its devices are turned into observations."""
        self._controls = {d.key: d.control for d in devices}
        ids = [model_id(d.key) for d in devices]
        self.devices_not_monitored = sum(1 for i in ids if i is None)
        self._guard.allow(i for i in ids if i is not None)
        for switch_id in ids:
            if switch_id is None or switch_id in self._guard.subscribed:
                continue
            await self._send(subscription(switch_id))

    async def close(self) -> None:
        self._end("server_stopped")
        if self._closed:
            return
        self._closed = True
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        try:
            if tasks:
                await asyncio.wait(tasks)
        finally:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(self._timings.close):
                    await self._socket.close()
            self._log_counts()

    # --- inside ----------------------------------------------------------------------

    async def _send(self, message: dict[str, Any]) -> None:
        if self._reason is not None:
            raise LiveFeedEnded(self._reason)
        try:
            self._guard.check(message)
        except Refused:
            # Never the frame's content: it could be the sign-in.
            _LOGGER.error("Refused to send an unconfirmed live connection message")
            self._end("refused_message")
            raise LiveFeedEnded("refused_message") from None
        try:
            await self._socket.send(json.dumps(message))
        except Exception as exc:
            _log_close(exc, "while sending")
            self._end("connection_lost")
            raise LiveFeedEnded("connection_lost") from None

    def _end(self, reason: EndReason) -> None:
        if self._reason is None:
            self._reason = reason
            self._items.append(_END)
            self._arrived.set()
            current = asyncio.current_task()
            for task in self._tasks:
                if task is not current:
                    task.cancel()

    def _put(self, item: Alive | Observation) -> None:
        if self._reason is None:
            self._items.append(item)
            self._arrived.set()

    async def _read(self) -> None:
        while self._reason is None:
            try:
                async with asyncio.timeout(self._timings.silence):
                    raw = await self._socket.recv()
            except TimeoutError:
                _LOGGER.info("Nothing arrived on the live connection within the silence limit")
                self._end("silent")
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log_close(exc, "")
                self._end("connection_lost")
                return
            at = self._clock()
            try:
                await self._take(raw, at)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # A message this code cannot handle: what it showed is unknown, so the
                # window ends here and the recorder reconnects with its backoff.
                _LOGGER.error("A live connection message could not be handled (%s); closing",
                              type(exc).__name__)  # fmt: skip
                self._end("connection_lost")
                return

    async def _take(self, raw: Any, at: datetime) -> None:
        if not isinstance(raw, str) or len(raw) > MAX_FRAME:
            _LOGGER.warning("A live connection frame was binary or too large; closing")
            self._end("connection_lost")
            return
        message = _parse(raw)
        if message is None:
            self._counts.unreadable += 1
            self._put(Alive(at))
            return
        kind = message.get("type")
        withdrawn = kind == "challenge" or (
            kind == "status" and message.get("status") in ("not ready", "unauthorized")
        )
        if withdrawn:
            self._put(Alive(at))
            _LOGGER.warning("The live connection's sign-in was withdrawn")
            self._end("sign_in_withdrawn")
            return
        seen = self._observation(message) if kind == "notification" else None
        if seen is None:
            self._put(Alive(at))
            return
        key, on, brightness, speed, exact, occupied, level, marked = seen
        source: Source = "no_cloud_client"
        if marked:  # the marker's value is never read, stored or logged
            matched = await self._matches_journal(key, at, on, level)
            source = "this_server" if matched else "cloud_client"
        self._put(Observation(at, key, source, on, brightness, speed, exact, occupied))

    async def _check_token(self) -> None:
        """Every so often, ask the session for its token (it signs in only when the token
        is due, as any read would). A different token ends the feed: what the service
        does to an open connection when the token is renewed is not known. After a failed
        sign-in, no check is made for 15 minutes, so a failing login is tried at most
        four times an hour from here."""
        while self._reason is None:
            await asyncio.sleep(self._timings.token_check)
            retry_at = self._session.sign_in_retry_at()
            if retry_at is not None and retry_at > self._clock():
                continue
            try:
                async with asyncio.timeout(self._timings.token_check_limit):
                    token, _ = await self._session.live_sign_in()
            except (HomeError, TimeoutError) as exc:
                code = exc.code if isinstance(exc, HomeError) else "TIMEOUT"
                _LOGGER.warning("The token check failed (%s); the connection is kept", code)
                continue
            if token != self._token:
                _LOGGER.info("The token was renewed")
                self._end("token_renewed")
                return

    def _observation(self, message: dict[str, Any]) -> _Seen | None:
        """What a notification shows about a device of the latest read, or None. Values
        that cannot be used are skipped and counted, never trusted."""
        notification = message.get("notification")
        if not isinstance(notification, dict):
            self._counts.unreadable += 1
            return None
        if notification.get("modelName") != MODEL:
            self._counts.other_models += 1
            return None
        if notification.get("event") != "saved":
            return None  # "deleted", and anything else
        raw_id = notification.get("modelId")
        key = str(raw_id) if type(raw_id) is int else None
        control = self._controls.get(key or "")
        data = notification.get("data")
        if key is None or control is None:
            return None  # not a device of the latest read
        if not isinstance(data, dict):
            self._counts.unreadable += 1
            return None
        on = brightness = speed = occupied = None
        exact = True
        level = None
        if "power" in data:
            if data["power"] in ("ON", "OFF"):
                on = data["power"] == "ON"
            else:
                self._counts.bad_values += 1
        if "brightness" in data:
            level = _level(data["brightness"])
            if level is None:
                self._counts.bad_values += 1
            elif control == "dimmer":
                brightness = level
            elif control == "fan_speeds":
                speed, exact = speed_of(level)
        if "motionOccupied" in data:
            if isinstance(data["motionOccupied"], bool):
                occupied = data["motionOccupied"]
            else:
                self._counts.bad_values += 1
        if on is None and brightness is None and speed is None and occupied is None:
            return None  # housekeeping only
        return key, on, brightness, speed, exact, occupied, level, "client_id" in data

    async def _matches_journal(
        self, key: str, at: datetime, on: bool | None, level: int | None
    ) -> bool:
        """Whether a request this server sent for *key* at most 10 s before *at*, not yet
        matched, asked for what the message shows. Uses the entry up."""
        if self._journal is None:
            return False
        for old in [e for e in self._consumed if at - e.at > LIFE]:
            self._consumed.discard(old)
        for entry in await asyncio.to_thread(self._journal.read):
            if entry.key != key or entry in self._consumed:
                continue
            if not timedelta(0) <= at - entry.at <= MATCH_WINDOW:
                continue
            if entry.power is not None:
                shown = on is entry.power
            else:
                shown = level == entry.brightness and on is not False
            if shown:
                self._consumed.add(entry)
                return True
        return False

    def _log_counts(self) -> None:
        counts = self._counts
        if counts.unreadable:
            _LOGGER.info("Ignored %d messages that could not be read", counts.unreadable)
        if counts.other_models:
            _LOGGER.info("Ignored %d messages about other kinds of record", counts.other_models)
        if counts.bad_values:
            _LOGGER.info("Ignored %d values that could not be used", counts.bad_values)


def _parse(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, str):
        return None
    try:
        message = json.loads(raw)
    except ValueError:
        return None
    return message if isinstance(message, dict) else None


def _level(value: Any) -> int | None:
    """A whole number from 0 to 100, or None. Never raises, whatever the value."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 100 else None
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value) if 0 <= value <= 100 else None
    return None


def _log_close(exc: BaseException, when: str) -> None:
    # The close code only: the reason the service gives is not logged.
    code = getattr(getattr(exc, "rcvd", None), "code", None)
    suffix = f" {when}" if when else ""
    if code is not None:
        _LOGGER.info("The live connection was closed%s (code %s)", suffix, code)
    else:
        _LOGGER.info("The live connection ended%s (%s)", suffix, type(exc).__name__)


async def open_feed(
    opener: SocketOpener,
    session: MyLevitonSession,
    journal: CommandJournal | None,
    consumed: set[JournalEntry],
    clock: Clock,
    timings: Timings,
    devices: Sequence[Device],
) -> LevitonFeed:
    """Open the socket, sign in, wait for "ready" and subscribe to *devices*."""
    try:
        async with asyncio.timeout(timings.token_check_limit):
            token, login = await session.live_sign_in()
    except TimeoutError:
        raise LiveFeedUnavailable from None
    try:
        async with asyncio.timeout(timings.open):
            socket = await opener(LIVE_URL)
    except TimeoutError:
        _LOGGER.warning("The live connection did not open in time")
        raise LiveFeedUnavailable from None
    except Exception as exc:
        _LOGGER.warning("The live connection could not be opened (%s)", type(exc).__name__)
        raise LiveFeedUnavailable from None
    feed = LevitonFeed(
        socket,
        LiveGuard(login),
        session=session,
        journal=journal,
        consumed=consumed,
        clock=clock,
        timings=timings,
        token=token,
    )
    try:
        try:
            async with asyncio.timeout(timings.ready):
                await feed.sign_in_and_wait_ready(login)
        except TimeoutError:
            _LOGGER.warning("The live connection was not ready in time")
            raise LiveFeedUnavailable from None
        await feed.subscribe(devices)
    except BaseException as exc:
        await feed.close()
        if isinstance(exc, LiveFeedEnded):
            raise LiveFeedUnavailable from None
        raise
    subscribed = len(devices) - feed.devices_not_monitored
    _LOGGER.info(
        "Live connection ready; %d devices subscribed (%d not monitored)",
        subscribed,
        feed.devices_not_monitored,
    )
    feed.start()
    return feed
