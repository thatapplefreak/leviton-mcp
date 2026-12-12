"""A fake live connection, linked to the fake cloud. Every value here is made up.

It stands in for the websocket to My Leviton, opened through the brand's injectable
opener, and records a problem (checked at teardown, failing the test even when the
server swallowed the error) for anything outside the confirmed protocol: any URL but
the confirmed one; a first frame other than the sign-in with exactly the cached login
response; a second sign-in; a subscription before "ready", to any model but
``IotSwitch``, with extra keys, an id that is not a whole number or not a switch of the
fake home, or a repeat on one connection; ``unsubscribe``; any other frame; any frame
on a closed connection; and any client ping.

Each connection follows a ``Script``. When the fake cloud accepts a PATCH for a switch
a connection subscribes to, that connection sends the cloud's echo with the cloud client
marker, as the real cloud does. Tests push anything else themselves.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from leviton_mcp.config import Settings

from .cloud import FakeCloud

LIVE_URL = "wss://socket.cloud.leviton.com"
CONNECTION_ID = "conn-0001"
MARKER = "client-0001"  # the cloud client marker's value: invented
_CLOSED = object()

HOUSEKEEPING = {
    "timeZoneName": "America/Denver",
    "dstStart": 1773000000,
    "dstEnd": 1793500000,
    "lat": 0.0,
    "long": 0.0,
    "canSetLevel": True,
    "lastUpdated": "2026-03-10T21:20:00.100Z",
}


def status(word: str) -> str:
    return json.dumps({"type": "status", "status": word, "connectionId": CONNECTION_ID})


KEEPALIVE = json.dumps({"type": "keepalive"})
CHALLENGE = json.dumps({"type": "challenge", "challenge": "c-0001"})


def notification(model_id: Any, data: dict, *, model: str = "IotSwitch",
                 event: str = "saved") -> str:  # fmt: skip
    return json.dumps(
        {
            "type": "notification",
            "notification": {"event": event, "modelName": model, "modelId": model_id, "data": data},
        }  # fmt: skip
    )


def at_device(switch_id: int, **fields: Any) -> str:
    """A change made at the device: the fields that changed, no cloud client marker."""
    data = {"prevLastUpdated": "2026-03-10T15:00:00.000Z", **HOUSEKEEPING}
    for name, value in fields.items():
        data[{"occupied": "motionOccupied"}.get(name, name)] = value
    return notification(switch_id, data)


def through_cloud(switch_id: int, **fields: Any) -> str:
    """A change another cloud client asked for: the cloud's echo, with the marker."""
    return notification(switch_id, {**fields, "client_id": MARKER, "id": switch_id,
                                    **HOUSEKEEPING})  # fmt: skip


def housekeeping_only(switch_id: int) -> str:
    return notification(switch_id, {"rssi": -52, "chgReason": 3, **HOUSEKEEPING})


@dataclass
class Script:
    """How one connection behaves.

    ``ready`` (default): "not ready" then "ready". ``unauthorized``: "not ready",
    "unauthorized", then a close with 1008. ``never_ready``: "not ready" only. ``late``:
    "ready" only after *late_by* seconds. ``refuse``: the connection cannot be opened.
    ``hang``: opening never completes.
    """

    status: str = "ready"
    late_by: float = 0.0
    hang_close: bool = False  # the close handshake never completes


class FakeSocket:
    def __init__(self, live: FakeLive, script: Script) -> None:
        self._live = live
        self._script = script
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self.received: list[Any] = []  # what the server sent, parsed
        self.ready_seen = False  # the server has received "ready"
        self.closed = False
        self.closed_by_server = False  # the server closed it, with a close frame
        self.subscribed: list[int] = []

    # --- what a test does ------------------------------------------------------------

    def push(self, message: Any) -> None:
        if not self.closed:
            self._queue.put_nowait(message)

    def drop(self, code: int = 1006) -> None:
        """The service or the network ends the connection."""
        self._queue.put_nowait((_CLOSED, code))

    # --- what the server does ----------------------------------------------------------

    async def send(self, text: str) -> None:
        live = self._live
        if self.closed:
            live.problem("a frame sent on a closed connection")
            return
        try:
            message = json.loads(text)
        except ValueError:
            live.problem("a frame that is not JSON")
            return
        self.received.append(message)
        if len(self.received) == 1:
            if message != {"token": live.cached_login()}:
                live.problem("the first frame is not the sign-in with the cached login")
                return
            self._answer_sign_in()
            return
        if isinstance(message, dict) and "token" in message:
            live.problem("a second sign-in")
            return
        inner = message.get("subscription") if isinstance(message, dict) else None
        if (
            not isinstance(message, dict)
            or set(message) != {"type", "subscription"}
            or message["type"] != "subscribe"
            or not isinstance(inner, dict)
            or set(inner) != {"modelName", "modelId"}
        ):
            live.problem(f"an unconfirmed frame: {message}")
            return
        if not self.ready_seen:
            live.problem("a subscription before ready")
        if inner["modelName"] != "IotSwitch":
            live.problem(f"a subscription to {inner['modelName']}")
        switch_id = inner["modelId"]
        if type(switch_id) is not int:
            live.problem(f"a subscription id that is not a whole number: {switch_id!r}")
            return
        if switch_id not in {s["id"] for s in live.cloud.switches}:
            live.problem(f"a subscription to a switch not in the home: {switch_id}")
        if switch_id in self.subscribed:
            live.problem(f"a second subscription to {switch_id}")
        self.subscribed.append(switch_id)

    def _answer_sign_in(self) -> None:
        script = self._script
        self.push(status("not ready"))
        if script.status == "ready":
            self.push(status("ready"))
        elif script.status == "unauthorized":
            self.push(status("unauthorized"))
            self.drop(1008)
        elif script.status == "late":
            asyncio.get_running_loop().call_later(script.late_by, self.push, status("ready"))

    async def recv(self) -> str | bytes:
        item = await self._queue.get()
        if isinstance(item, tuple) and item and item[0] is _CLOSED:
            self._queue.put_nowait(item)
            raise ConnectionClosedError(Close(item[1], "canned close"), None)
        if item == status("ready"):
            self.ready_seen = True
        return item

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.closed_by_server = True
            self._live.closed_at.append(asyncio.get_running_loop().time())
        self._queue.put_nowait((_CLOSED, 1000))
        if self._script.hang_close:
            await asyncio.Event().wait()

    async def ping(self, data: Any = None) -> None:
        self._live.problem("a client ping")

    def accepted(self, switch_id: int, changed: dict) -> None:
        if not self.closed and switch_id in self.subscribed:
            self.push(through_cloud(switch_id, **changed))


@dataclass
class FakeLive:
    """Opens fake connections. Pass ``open`` where the brand is built."""

    cloud: FakeCloud
    settings: Settings
    scripts: list[Script] = field(default_factory=list)  # one per connection, in order
    urls: list[str] = field(default_factory=list)
    sockets: list[FakeSocket] = field(default_factory=list)
    closed_at: list[float] = field(default_factory=list)
    attempts: int = 0
    echo: bool = True  # the cloud echoes each accepted PATCH at once
    _opened: asyncio.Event | None = None

    def __post_init__(self) -> None:
        self.cloud.on_accepted.append(self._accepted)

    @property
    def current(self) -> FakeSocket:
        return self.sockets[-1]

    def problem(self, text: str) -> None:
        self.cloud.problems.append(f"live connection: {text}")

    def cached_login(self) -> Any:
        return json.loads(self.settings.token_path.read_text())

    async def open(self, url: str) -> FakeSocket:
        self.urls.append(url)
        self.attempts += 1
        if url != LIVE_URL:
            self.problem(f"a connection to {url}")
        script = self.scripts.pop(0) if self.scripts else Script()
        if script.status == "refuse":
            raise ConnectionRefusedError("canned refusal")
        if script.status == "hang":
            await asyncio.Event().wait()
        socket = FakeSocket(self, script)
        self.sockets.append(socket)
        return socket

    def _accepted(self, switch_id: int, changed: dict) -> None:
        if not self.echo:
            return
        for socket in self.sockets:
            socket.accepted(switch_id, changed)

    def check(self) -> None:
        for socket in self.sockets:
            if not socket.closed:
                self.problem("a connection left open")
