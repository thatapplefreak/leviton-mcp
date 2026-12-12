"""The live connection's outgoing guard. Like the HTTP client's allow-list, it is tested
directly: every frame the server could send passes through it."""

import dataclasses
import logging

import pytest
from fastmcp import Client

from leviton_mcp.leviton import live as live_module
from leviton_mcp.leviton.live import LiveGuard, Refused

from .cloud import login_response, switch
from .conftest import RECORD_FAST, eventually, lines_of

LOGIN = login_response()
SIGN_IN = {"token": LOGIN}


def subscribe(model_id, model="IotSwitch", **extra):
    return {"type": "subscribe", "subscription": {"modelName": model, "modelId": model_id},
            **extra}  # fmt: skip


def guard(ready: bool = True, allowed=(201, 202)) -> LiveGuard:
    checked = LiveGuard(LOGIN)
    checked.check(SIGN_IN)
    if ready:
        checked.ready()
    checked.allow(allowed)
    return checked


def test_the_sign_in_then_subscriptions_pass():
    checked = guard()
    checked.check(subscribe(201))
    checked.check(subscribe(202))
    assert checked.subscribed == {201, 202}


@pytest.mark.parametrize(
    "frame",
    [
        {"type": "unsubscribe", "subscription": {"modelName": "IotSwitch", "modelId": 201}},
        subscribe(201, "IotWhem"),
        subscribe(201, "ResidentialBreaker"),
        subscribe(201, "IotCt"),
        subscribe(201, "ResidentialBreakerPanel"),
        subscribe(201, "iotswitch"),
        subscribe(201, extra=1),
        {"type": "subscribe", "subscription": {"modelName": "IotSwitch", "modelId": 201,
                                               "x": 1}},
        subscribe("201"),
        subscribe(201.0),
        subscribe(True),
        subscribe(0),
        subscribe(-201),
        subscribe(999),  # not in the latest home read
        SIGN_IN,  # a second sign-in
        {"token": LOGIN, "type": "subscribe"},
        {"type": "challenge", "answer": "x"},
        {"type": "ping"},
        {},
        [subscribe(201)],
        "subscribe",
    ],
)  # fmt: skip
def test_anything_else_is_refused(frame):
    with pytest.raises(Refused):
        guard().check(frame)


def test_a_subscription_before_ready_is_refused():
    with pytest.raises(Refused):
        guard(ready=False).check(subscribe(201))


def test_a_repeated_subscription_is_refused():
    checked = guard()
    checked.check(subscribe(201))
    with pytest.raises(Refused):
        checked.check(subscribe(201))


@pytest.mark.parametrize("first", [subscribe(201), {"token": {**LOGIN, "id": "other"}}, {}])
def test_the_first_frame_must_be_the_sign_in(first):
    checked = LiveGuard(LOGIN)
    checked.ready()
    checked.allow([201])
    with pytest.raises(Refused):
        checked.check(first)


async def test_a_refused_frame_is_not_sent_and_ends_the_window(
    live, cloud, settings, make_recording_server, monkeypatch, caplog
):
    """A new device appears at the hourly read; the frame built for it is refused (here, a
    made-up fault turns it into a panel subscription)."""
    timings = dataclasses.replace(RECORD_FAST, refresh=0.05)
    async with Client(make_recording_server(recorder_timings=timings)):
        await eventually(lambda: lines_of(settings, "window_started"))
        monkeypatch.setattr(live_module, "subscription", lambda n: subscribe(n, "IotWhem"))
        cloud.switches.append(switch(206, "Loft Lamp", "D26HD", "table-lamp", 11))
        with caplog.at_level(logging.ERROR):
            await eventually(lambda: lines_of(settings, "window_ended"))
    assert lines_of(settings, "window_ended")[0]["reason"] == "refused_message"
    assert all(f.get("subscription", {}).get("modelName") != "IotWhem"
               for s in live.sockets for f in s.received)  # fmt: skip
    assert live.sockets[0].closed_by_server
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert "Refused to send an unconfirmed live connection message" in errors
    assert "IotWhem" not in " ".join(errors)


async def test_a_device_whose_key_is_not_a_number_is_never_subscribed(
    live, cloud, settings, make_recording_server
):
    from fastmcp import Client as _Client

    from .conftest import data

    odd = switch(207, "Odd Lamp", "D26HD", "table-lamp", 11)
    odd["id"] = "x-207"
    cloud.switches.append(odd)
    async with _Client(make_recording_server()) as client:
        await eventually(lambda: lines_of(settings, "window_started"))
        result = await data(client, "history")
    assert live.current.subscribed == [201, 202, 203, 204]
    assert result["monitoring"]["devices_not_monitored"] == 1


async def test_the_real_opener_turns_off_pings_and_proxies(monkeypatch):
    """The real socket is opened with no automatic client pings, no proxy from the
    environment, a 1 MiB frame limit and a 2 s close limit, to the confirmed URL only."""
    import websockets.asyncio.client as client_module

    calls = []

    async def fake_connect(url, **kwargs):
        calls.append((url, kwargs))
        return "socket"

    monkeypatch.setattr(client_module, "connect", fake_connect)
    assert await live_module.open_websocket(live_module.LIVE_URL) == "socket"
    ((url, kwargs),) = calls
    assert url == "wss://socket.cloud.leviton.com"
    assert kwargs == {
        "proxy": None,
        "open_timeout": None,
        "ping_interval": None,
        "close_timeout": 2.0,
        "max_size": 1 << 20,
    }


def test_the_brand_opens_the_real_socket_by_default(settings):
    from leviton_mcp.leviton import connect

    brand = connect(settings)
    assert brand._opener is live_module.open_websocket
