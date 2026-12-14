"""Shared fixtures. Everything here is a mock: no test touches the network."""

from __future__ import annotations

import asyncio
import importlib
import json
import socket
import warnings
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastmcp import Client

from leviton_mcp.config import Settings
from leviton_mcp.leviton import connect
from leviton_mcp.leviton.adapter import Timings
from leviton_mcp.recorder import RecorderTimings
from leviton_mcp.server import build_server

from .cloud import EMAIL, PASSWORD, FakeCloud, login_response
from .live import FakeLive

# 15:20 in the invented home's zone (America/Denver, daylight time).
NOW = datetime(2026, 3, 10, 21, 20, tzinfo=UTC)
# The timings, shortened so that no test waits seconds. The circuit watch reads every
# 0.05 s for at most 0.6 s, each read cut off after 0.25 s.
FAST = Timings(
    request=1.0,
    retry_pause=0.05,
    watch_first=0.05,
    watch_between=0.05,
    watch_total=0.6,
    watch_read=0.25,
)
# The live connection's limits, shortened; silence and the token check are left long
# unless a test is about them.
LIVE_FAST = Timings(
    request=1.0,
    retry_pause=0.05,
    open=0.5,
    ready=0.5,
    silence=60.0,
    close=0.5,
    token_check=60.0,
    token_check_limit=1.0,
)
# The recorder's intervals, shortened; the hourly refresh and prune are left long unless a
# test is about them.
RECORD_FAST = RecorderTimings(
    read=1.0, refresh=3600.0, status=0.05, prune=3600.0, lock_retry=0.05,
    history_retry=0.05, stop=3.0,
)  # fmt: skip

# Every way the websocket library opens a client connection, by module.
WEBSOCKET_CONNECTS = {
    "websockets": ("connect", "unix_connect"),
    "websockets.asyncio.client": ("connect", "unix_connect"),
    "websockets.sync.client": ("connect", "unix_connect"),
    "websockets.legacy.client": ("connect", "unix_connect", "Connect"),
    "websockets.trio.client": ("connect", "unix_connect"),
}


class NetworkAttempts(list):
    """Every attempt to reach the network during a test: a socket connection, a name
    lookup or a websocket. Each fails at once, and any attempt fails the test at teardown,
    so one the code under test swallows is still caught."""


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Fail loudly if anything tries to open a real connection, or any websocket."""
    attempts = NetworkAttempts()

    def refuser(kind: str, message: str):
        def refuse(*args, **kwargs):
            target = args[1] if kind == "socket" and len(args) > 1 else args[0] if args else None
            attempts.append((kind, target if kind != "socket" else repr(target)))
            raise AssertionError(message)

        return refuse

    refuse = refuser("socket", "tests must not open network connections")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(
        socket, "getaddrinfo", refuser("name lookup", "tests must not look up host names")
    )
    refuse_websocket = refuser("websocket", "nothing in this server may open a websocket")
    for name, functions in WEBSOCKET_CONNECTS.items():
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)  # the legacy module
                module = importlib.import_module(name)
        except ImportError:  # an optional backend that is not installed
            continue
        for function in functions:
            if hasattr(module, function):
                monkeypatch.setattr(module, function, refuse_websocket)
    yield attempts
    assert list(attempts) == [], f"the network was reached for: {list(attempts)}"


class FakeClock:
    """The wall clock, and a monotonic clock beside it. ``advance`` moves both, as time
    passing does; setting ``now`` directly is a step of the wall clock only."""

    def __init__(self, now: datetime = NOW) -> None:
        self.now = now
        self.elapsed = 0.0

    def __call__(self) -> datetime:
        return self.now

    def monotonic(self) -> float:
        return self.elapsed

    def advance(self, **delta: float) -> None:
        step = timedelta(**delta)
        self.now += step
        self.elapsed += step.total_seconds()


class FakeSleep:
    """The recorder's backoff wait: records each delay and moves the fake clock instead of
    waiting. After *hold_after* waits it blocks (until cancelled), so that a recorder that
    keeps failing cannot spin."""

    def __init__(self, clock: FakeClock, hold_after: int = 20) -> None:
        self.clock = clock
        self.delays: list[float] = []
        self.hold_after = hold_after
        self._released: asyncio.Event | None = None

    def release(self) -> None:
        """Let a held wait finish, and stop holding."""
        self.hold_after = 1_000_000
        if self._released is not None:
            self._released.set()

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)
        self.clock.advance(seconds=seconds)
        if len(self.delays) >= self.hold_after:
            self._released = asyncio.Event()
            await self._released.wait()
        await asyncio.sleep(0)


async def eventually(predicate: Callable[[], Any], limit: float = 5.0) -> Any:
    """Wait until *predicate* returns something true, and return it. It is polled: what
    it watches (files, fakes) has no event to wait on."""
    async with asyncio.timeout(limit):
        while not (value := predicate()):  # noqa: ASYNC110
            await asyncio.sleep(0.005)
    return value


def history_lines(settings: Settings) -> list[dict]:
    path = settings.history_path
    if not path.exists():
        return []
    lines = []
    for line in path.read_text().splitlines():
        try:
            lines.append(json.loads(line))
        except ValueError:
            continue
    return lines


def lines_of(settings: Settings, kind: str) -> list[dict]:
    return [line for line in history_lines(settings) if line.get("type") == kind]


def no_op(reference: str, token: str | None = None) -> str:
    raise AssertionError("op must not be called")


def write_probe_token(settings: Settings, response: dict | None = None) -> None:
    """Cache a token the way the research probe does: the whole login response."""
    path = settings.token_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600)
    path.write_text(json.dumps(response or login_response()))


@pytest.fixture
def settings(tmp_path) -> Settings:
    settings = Settings(config_dir=tmp_path / "config", state_dir=tmp_path / "state")
    write_probe_token(settings)
    return settings


@pytest.fixture
def cloud():
    fake = FakeCloud()
    yield fake
    # An unconfirmed or unexpected request fails the test even when the server turned
    # it into an error result that the test did not look at.
    assert fake.problems == [], fake.problems


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def env() -> dict[str, str]:
    return {"LEVITON_EMAIL": EMAIL, "LEVITON_PASSWORD": PASSWORD}


@pytest.fixture
def make_server(settings, cloud, clock, env) -> Callable[..., Any]:
    def make(**overrides: Any):
        brand = connect(
            overrides.get("settings", settings),
            transport=cloud.transport(),
            clock=clock,
            env=overrides.get("env", env),
            op_reader=overrides.get("op_reader", no_op),
            timings=overrides.get("timings", FAST),
        )
        return build_server(brand, overrides.get("settings", settings), clock=clock)

    return make


@pytest.fixture
def live(cloud, settings):
    fake = FakeLive(cloud, settings)
    yield fake
    fake.check()


@pytest.fixture
def sleep(clock) -> FakeSleep:
    return FakeSleep(clock)


@pytest.fixture
def make_recorder_brand(settings, cloud, clock, env, live) -> Callable[..., Any]:
    def make(**overrides: Any):
        return connect(
            overrides.get("settings", settings),
            transport=cloud.transport(),
            clock=clock,
            env=overrides.get("env", env),
            op_reader=no_op,
            timings=overrides.get("timings", LIVE_FAST),
            opener=overrides.get("opener", live.open),
            monotonic=clock.monotonic,
        )

    return make


@pytest.fixture
def make_recording_server(settings, clock, sleep, make_recorder_brand) -> Callable[..., Any]:
    """A server built as the HTTP service builds it (recording on), over the fake cloud and
    the fake live connection."""

    def make(**overrides: Any):
        return build_server(
            make_recorder_brand(**overrides),
            overrides.get("settings", settings),
            clock=clock,
            recording=True,
            sleep=overrides.get("sleep", sleep),
            recorder_timings=overrides.get("recorder_timings", RECORD_FAST),
            monotonic=clock.monotonic,
        )

    return make


@pytest.fixture
async def client(make_server):
    async with Client(make_server()) as connected:
        yield connected


async def call(client: Client, name: str, **arguments: Any):
    return await client.call_tool(name, arguments, raise_on_error=False)


async def data(client: Client, name: str, **arguments: Any) -> dict:
    result = await call(client, name, **arguments)
    assert not result.is_error, result.content[0].text
    return result.structured_content


async def error(client: Client, name: str, **arguments: Any) -> str:
    result = await call(client, name, **arguments)
    assert result.is_error, result.structured_content
    return result.content[0].text


def code_of(text: str) -> str:
    assert text.startswith("["), text
    return text[1 : text.index("]")]
