"""The live connection: when it is opened, what it may send, and that nothing else can be
sent on it. Observed through the tools and the fake live connection, and through the
guarded connection itself, as the HTTP client's allow-list is."""

import asyncio
import json
import socket

import pytest
from fastmcp import Client

from leviton_mcp.brand import Instruction
from leviton_mcp.leviton import connect
from leviton_mcp.leviton.adapter import Timings
from leviton_mcp.leviton.live import LIVE_URL, LiveConnection, open_websocket

from .cloud import HANG, FakeCloud, login_response
from .conftest import data, error, no_op
from .live import FakeLive

READS = [
    ("list_devices", {}),
    ("what_is_on", {}),
    ("list_panels", {}),
    ("current_draw", {}),
]


async def test_reads_and_kind_changes_never_open_it(live, client):
    for name, arguments in READS:
        await data(client, name, **arguments)
    await data(client, "set_device_kind", device="Den Hearth", kind="appliance")
    assert live.opened == 0


async def test_one_connection_per_command_that_sends_closed_each_time(cloud, live, client):
    await data(client, "turn_on", device="Study Lamp")
    await data(client, "turn_off", kind="light")
    await error(client, "turn_on", device="Nobody")
    await data(client, "turn_on", device="Porch Light")  # offline: nothing is sent
    assert live.opened == 2 and live.closed == 2
    assert live.urls == [LIVE_URL, LIVE_URL]


async def test_it_is_closed_after_a_failure(cloud, live, client):
    cloud.patch_replies[201] = [429]
    await data(client, "turn_on", device="Study Lamp")
    assert live.closed == 1


async def test_sign_in_first_with_the_cached_login_then_only_subscriptions(settings, live, client):
    await data(client, "turn_off", kind="light")
    (socket_,) = live.sockets
    first, *rest = socket_.received
    assert first == {"token": json.loads(settings.token_path.read_text())}
    # In the order sent (room, then name). The offline light is not sent to, so it is not
    # subscribed to; and there is never an unsubscribe.
    assert rest == [
        {"type": "subscribe", "subscription": {"modelName": "IotSwitch", "modelId": 203}},
        {"type": "subscribe", "subscription": {"modelName": "IotSwitch", "modelId": 201}},
    ]


async def test_a_fresh_sign_in_is_what_the_connection_signs_in_with(settings, cloud, live, client):
    settings.token_path.unlink()
    fresh = login_response("tok-" + "9" * 56, created="2026-03-10T21:00:00.000Z")
    cloud.login_replies = [(200, fresh)]
    await data(client, "turn_on", device="Study Lamp")
    assert live.sockets[0].received[0] == {"token": fresh}


async def test_without_the_fake_it_fails_rather_than_connecting(
    cloud, live, make_server, monkeypatch
):
    """A test that forgot to inject the fake reaches no network: the name lookup is
    refused, the command carries on without the connection."""
    attempts = []

    def refuse(*args, **kwargs):
        attempts.append(args[0])
        raise AssertionError("tests must not open network connections")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    async with Client(make_server(socket_opener=open_websocket)) as client:
        result = await data(client, "turn_on", device="Study Lamp")
    assert attempts == ["socket.cloud.leviton.com"]
    assert result["devices"][0]["reason"] == "no_live_connection"


# --- the guard -----------------------------------------------------------------------


class RecordingSocket:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.closed = False

    async def send(self, message: str) -> None:
        self.sent.append(message)
        if json.loads(message).get("token"):
            self.replies = [json.dumps({"type": "status", "status": "ready"})]

    async def recv(self) -> str:
        if getattr(self, "replies", None):
            return self.replies.pop(0)
        await asyncio.sleep(3600)
        return ""

    async def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize("switch_id", ["201", True, 20.1, None])
async def test_the_guard_refuses_any_other_subscription_before_it_is_sent(switch_id):
    recording = RecordingSocket()

    async def opener(url: str):
        return recording

    connection = LiveConnection(opener, login_response())
    # Refused before it is sent; the command carries on without the connection.
    assert await connection.open_and_watch([switch_id], ready_timeout=1, settle=0) is False
    assert [json.loads(m) for m in recording.sent] == [{"token": login_response()}]
    assert recording.closed


async def test_the_guard_passes_the_sign_in_and_a_switch_subscription():
    recording = RecordingSocket()

    async def opener(url: str):
        assert url == "wss://socket.cloud.leviton.com"
        return recording

    connection = LiveConnection(opener, login_response())
    assert await connection.open_and_watch([7], ready_timeout=1, settle=0)
    await connection.close()
    assert [json.loads(m) for m in recording.sent] == [
        {"token": login_response()},
        {"type": "subscribe", "subscription": {"modelName": "IotSwitch", "modelId": 7}},
    ]


# --- the fake catches what the guard should have stopped -----------------------------


@pytest.mark.parametrize(
    ("messages", "problem"),
    [
        ([{"token": {"id": "other"}}], "not the sign-in"),
        ([{"type": "subscribe", "subscription": {"modelName": "IotSwitch", "modelId": 1}}],
         "not the sign-in"),
        (["SIGN_IN", {"type": "unsubscribe",
                      "subscription": {"modelName": "IotSwitch", "modelId": 1}}],
         "unconfirmed message"),
        (["SIGN_IN", "READY", {"type": "subscribe",
                               "subscription": {"modelName": "IotWhem", "modelId": 1}}],
         "subscription to IotWhem"),
        (["SIGN_IN", "READY", {"type": "subscribe",
                               "subscription": {"modelName": "IotSwitch", "modelId": "1"}}],
         "not a number"),
        (["SIGN_IN", {"type": "subscribe",
                      "subscription": {"modelName": "IotSwitch", "modelId": 1}}],
         "before ready"),
        (["SIGN_IN", "READY", {"type": "subscribe", "subscription": {"modelName": "IotSwitch",
                                                                     "modelId": 1}, "x": 1}],
         "unconfirmed message"),
    ],
)  # fmt: skip
async def test_the_fake_records_any_unconfirmed_message(settings, messages, problem):
    cloud = FakeCloud()  # its own, so that the problems recorded here fail nothing else
    fake = FakeLive(cloud, settings)
    connection = await fake.open(LIVE_URL)
    for message in messages:
        if message == "READY":
            while json.loads(await connection.recv()).get("status") != "ready":
                pass
            continue
        if message == "SIGN_IN":
            message = {"token": json.loads(settings.token_path.read_text())}
        await connection.send(json.dumps(message))
    await connection.close()
    assert len(cloud.problems) == 1 and problem in cloud.problems[0], cloud.problems


async def test_the_fake_records_another_address(settings):
    cloud = FakeCloud()
    fake = FakeLive(cloud, settings)
    await (await fake.open("wss://my.leviton.com/socket/websocket")).close()
    assert cloud.problems == [
        "live connection: a connection to wss://my.leviton.com/socket/websocket"
    ]


# --- cancellation ----------------------------------------------------------------------

SWITCH_OFF = ("PATCH", "/api/IotSwitches/201", {"power": "OFF"})


@pytest.fixture
async def slow_brand(settings, cloud, live, clock, env):
    """The real brand over the fakes, with the real (long) timings, so that each stage of a
    command lasts long enough to be cancelled in."""
    brand = connect(
        settings,
        transport=cloud.transport(),
        clock=clock,
        env=env,
        op_reader=no_op,
        socket_opener=live.open,
        timings=Timings(),
    )
    yield brand
    await brand.close()


def readers_running() -> list:
    return [
        t
        for t in asyncio.all_tasks()
        if not t.done() and t.get_coro().__qualname__ == "LiveConnection._read"
    ]


@pytest.mark.parametrize("stage", ["opening", "settling", "sending", "waiting"])
async def test_cancelling_a_command_closes_the_live_connection(cloud, live, slow_brand, stage):
    """A client may cancel a tool call at any moment: the connection must not stay open,
    signed in, with its reader running."""
    if stage == "opening":
        live.never_ready = True
        reached = ("ws", "sign-in")
    elif stage == "settling":
        reached = ("ws", "subscribe", 201)
    elif stage == "sending":
        cloud.patch_replies[201] = [HANG]
        reached = SWITCH_OFF
    else:
        live.scripts[201] = "silent"
        reached = SWITCH_OFF
    home = await slow_brand.read_home()
    lamp = next(d for d in home.devices if d.name == "Study Lamp")
    task = asyncio.create_task(
        slow_brand.run_command([(lamp, Instruction("power_off"))], lambda: None)
    )
    await asyncio.wait_for(cloud.timeline.reached(reached), 2)
    if stage == "waiting":
        await asyncio.sleep(0.1)  # the request has been answered; the wait has begun
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [s.closed for s in live.sockets] == [True]
    assert cloud.timeline[-1] == ("ws", "close")
    assert readers_running() == []
