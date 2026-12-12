"""A fake live connection, linked to the fake cloud. Every value here is made up.

It stands in for the websocket to My Leviton and records a problem (checked at
teardown, like the cloud's) for anything outside the confirmed protocol: another
URL, a first message other than the sign-in with the cached login response, a
subscription before "ready", any model but ``IotSwitch``, an id that is not a
number, or any other message (``unsubscribe`` included).

When the fake cloud accepts a PATCH for a subscribed switch, the connection sends the
cloud's echo (with ``client_id``) at once, then the device's own message according to
that switch's script:

- ``reports`` (default): the device's report, without ``client_id``.
- ``silent``: never.
- ``contradicts``: a report carrying a different ``power`` or ``brightness``.
- ``after_close``: only after the command has closed the connection, so never seen.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any

from leviton_mcp.config import Settings

from .cloud import FakeCloud

LIVE_URL = "wss://socket.cloud.leviton.com"
_CLOSED = object()
READY = json.dumps({"type": "status", "status": "ready", "connectionId": "conn-0001"})

HOUSEKEEPING = {
    "timeZoneName": "America/Denver",
    "dstStart": "2026-03-08T09:00:00.000Z",
    "dstEnd": "2026-11-01T08:00:00.000Z",
    "lat": 0.0,
    "long": 0.0,
    "canSetLevel": True,
}


def notification(switch_id: Any, data: dict, *, model: str = "IotSwitch") -> str:
    return json.dumps(
        {
            "type": "notification",
            "notification": {
                "event": "saved",
                "modelName": model,
                "modelId": switch_id,
                "data": data,
            },
        }
    )


def echo(switch_id: int, body: dict) -> str:
    return notification(
        switch_id,
        {
            **body,
            "client_id": "client-0001",
            "lastUpdated": "2026-03-10T21:20:00.100Z",
            "prevLastUpdated": "2026-03-10T15:00:00.000Z",
            **HOUSEKEEPING,
        },
    )


def report(switch_id: int, **extra: Any) -> str:
    return notification(
        switch_id,
        {"rssi": -51, "chgReason": "remote", "lastUpdated": "2026-03-10T21:20:01.000Z",
         **HOUSEKEEPING, **extra},
    )  # fmt: skip


def contradiction(body: dict) -> dict:
    if "power" in body:
        return {"power": "OFF" if body["power"] == "ON" else "ON"}
    return {"brightness": body["brightness"] - 1 if body["brightness"] > 1 else 2}


class FakeSocket:
    def __init__(self, live: FakeLive) -> None:
        self._live = live
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self.received: list[Any] = []  # what the server sent, parsed
        self.ready = False
        self.closed = False
        self.subscribed: set[int] = set()
        self.subscribed_at: float | None = None
        self.held: list[str] = []  # device messages that would come after the close

    def push(self, message: Any) -> None:
        if not self.closed:
            self._queue.put_nowait(message)

    def drop(self) -> None:
        """The cloud closes the connection."""
        self._queue.put_nowait(_CLOSED)

    async def send(self, text: str) -> None:
        live = self._live
        if self.closed:
            live.problem("a message sent on a closed connection")
            return
        try:
            message = json.loads(text)
        except ValueError:
            live.problem("a message that is not JSON")
            return
        self.received.append(message)
        if len(self.received) == 1:
            if message != {"token": live.cached_login()}:
                live.problem("the first message is not the sign-in with the cached login")
                return
            live.cloud.timeline.append(("ws", "sign-in"))
            if not live.never_ready:
                self.push(json.dumps({"type": "status", "status": "not ready",
                                      "connectionId": "conn-0001"}))  # fmt: skip
                for extra in live.extra_messages:
                    self.push(extra)
                self.push(READY)
            return
        subscription = message.get("subscription") if isinstance(message, dict) else None
        if (
            not isinstance(message, dict)
            or set(message) != {"type", "subscription"}
            or message["type"] != "subscribe"
            or not isinstance(subscription, dict)
            or set(subscription) != {"modelName", "modelId"}
        ):
            live.problem(f"an unconfirmed message: {message}")
            return
        if not self.ready:
            live.problem("a subscription before ready")
        if subscription["modelName"] != "IotSwitch":
            live.problem(f"a subscription to {subscription['modelName']}")
        switch_id = subscription["modelId"]
        if type(switch_id) is not int:
            live.problem(f"a subscription id that is not a number: {switch_id!r}")
            return
        if self._live.hang_subscribe:
            await asyncio.Event().wait()
        if switch_id in self.subscribed:
            live.problem(f"a second subscription to {switch_id}")
        self.subscribed.add(switch_id)
        self.subscribed_at = time.monotonic()
        live.cloud.timeline.append(("ws", "subscribe", switch_id))

    async def recv(self) -> str:
        item = await self._queue.get()
        if item is _CLOSED:
            self._queue.put_nowait(_CLOSED)
            raise ConnectionError("closed")  # websockets raises its own ConnectionClosed
        if item == READY:
            self.ready = True  # the server has now seen "ready"
        return item

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._live.closed += 1
            self._live.cloud.timeline.append(("ws", "close"))
        self._queue.put_nowait(_CLOSED)

    def accepted(self, switch_id: int, body: dict) -> None:
        if self.closed or switch_id not in self.subscribed:
            return
        self.push(echo(switch_id, body))
        script = self._live.scripts.get(switch_id, "reports")
        if script == "reports":
            self.push(report(switch_id))
        elif script == "contradicts":
            self.push(report(switch_id, **contradiction(body)))
        elif script == "after_close":
            self.held.append(report(switch_id))
        self._live.accepted += 1
        if self._live.drop_after == self._live.accepted:
            self.drop()


@dataclass
class FakeLive:
    """Opens fake sockets. Pass ``open`` where the brand is built."""

    cloud: FakeCloud
    settings: Settings
    scripts: dict[int, str] = field(default_factory=dict)
    refuse: bool = False  # the connection cannot be opened
    never_ready: bool = False
    hang_subscribe: bool = False  # a subscription is never taken
    drop_after: int | None = None  # the cloud closes the connection after this many PATCHes
    extra_messages: list[str] = field(default_factory=list)  # sent before "ready"
    urls: list[str] = field(default_factory=list)
    sockets: list[FakeSocket] = field(default_factory=list)
    closed: int = 0
    accepted: int = 0

    def __post_init__(self) -> None:
        self.cloud.on_accepted.append(self._accepted)

    @property
    def opened(self) -> int:
        return len(self.sockets)

    def problem(self, text: str) -> None:
        self.cloud.problems.append(f"live connection: {text}")

    def cached_login(self) -> Any:
        return json.loads(self.settings.token_path.read_text())

    async def open(self, url: str) -> FakeSocket:
        self.urls.append(url)
        if url != LIVE_URL:
            self.problem(f"a connection to {url}")
        if self.refuse:
            raise ConnectionRefusedError("canned refusal")
        socket = FakeSocket(self)
        self.sockets.append(socket)
        self.cloud.timeline.append(("ws", "open"))
        return socket

    def _accepted(self, switch_id: int, body: dict) -> None:
        for socket in self.sockets:
            socket.accepted(switch_id, body)

    def subscriptions(self) -> list[set[int]]:
        return [s.subscribed for s in self.sockets]

    def check_closed(self) -> None:
        for socket in self.sockets:
            if not socket.closed:
                self.problem("a connection left open")
