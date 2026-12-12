"""Monitoring windows: when they start and end, changes found at reconnect and in a later
read, and what the history tool says about gaps."""

import dataclasses

from fastmcp import Client

from .cloud import switch
from .conftest import RECORD_FAST, data, eventually, lines_of
from .live import KEEPALIVE, at_device


async def started(settings, count: int = 1) -> None:
    await eventually(lambda: len(lines_of(settings, "window_started")) >= count)


async def test_messages_during_the_baseline_read_are_applied_after_it(
    live, cloud, settings, clock, make_recording_server
):
    reads = []

    def during_baseline(item):
        if item[:2] == ("GET", "/api/Residences/4101/iotSwitches"):
            reads.append(item)
            if len(reads) == 2:  # the baseline read: the subscriptions are in
                live.current.push(at_device(203, power="ON"))  # the read shows it too
                cloud.switch(203)["power"] = "ON"
                live.current.push(at_device(201, brightness=70))  # the read does not

    cloud.timeline.hooks.append(during_baseline)
    async with Client(make_recording_server()):
        await started(settings)
        clock.advance(seconds=30)
        live.current.push(KEEPALIVE)
        await eventually(lambda: lines_of(settings, "change"))
    (change,) = lines_of(settings, "change")
    assert change["change"] == "brightness" and change["brightness"] == 70
    assert change["t"] == lines_of(settings, "window_started")[0]["t"]


async def test_a_change_during_a_gap_is_found_at_reconnect(
    live, cloud, settings, clock, make_recording_server
):
    async with Client(make_recording_server()):
        await started(settings)
        clock.advance(minutes=1)
        live.current.push(KEEPALIVE)
        await eventually(lambda: _status_confirms(settings, "2026-03-10T21:21:00.000Z"))
    clock.advance(minutes=30)
    cloud.switch(201)["power"] = "OFF"
    cloud.switch(202)["brightness"] = 100
    async with Client(make_recording_server()) as client:
        await started(settings, 2)
        result = await data(client, "history", since="2026-03-10T14:00")
    found = [c for c in result["changes"] if c["at"] is None]
    # Newest first; both have the same time, so the later written (the fan) comes first.
    assert [(c["device"], c["change"]) for c in found] == [
        ("Den Fan", "speed"),
        ("Study Lamp", "off"),
    ]
    lamp = next(c for c in found if c["device"] == "Study Lamp")
    assert lamp["between"] == {
        "from": "2026-03-10T15:21:00-06:00",
        "to": "2026-03-10T15:51:00-06:00",
    }
    assert lamp["found"] == "at_reconnect" and lamp["source"] == "unknown"
    assert "via" not in lamp
    assert lamp["previous"] == {"state": "on", "brightness": 40}
    assert "between_note" in result
    monitoring = result["monitoring"]
    assert monitoring["monitored"] == "part"
    assert {"from": "2026-03-10T15:21:00-06:00", "to": "2026-03-10T15:51:00-06:00"} in (
        monitoring["gaps"]
    )
    assert monitoring["windows"][0]["end_reason"] == "server_stopped"
    assert "gaps_note" in result


def _status_confirms(settings, moment: str) -> bool:
    import json

    path = settings.monitoring_status_path
    return path.exists() and json.loads(path.read_text()).get("confirmed_until") == moment


async def test_a_change_the_connection_missed_is_found_in_the_hourly_read(
    live, cloud, settings, clock, make_recording_server
):
    timings = dataclasses.replace(RECORD_FAST, refresh=0.05)
    async with Client(make_recording_server(recorder_timings=timings)) as client:
        await started(settings)
        clock.advance(minutes=6)
        cloud.switch(203)["power"] = "ON"  # no message came
        await eventually(lambda: lines_of(settings, "window_ended"))
        await started(settings, 2)
        result = await data(client, "history")
    (change,) = [c for c in lines_of(settings, "change")]
    assert change["found"] == "in_read" and change["change"] == "on"
    assert change["between"] == {
        "from": "2026-03-10T21:20:00.000Z",
        "to": "2026-03-10T21:26:00.000Z",
    }
    assert lines_of(settings, "window_ended")[0]["reason"] == "missed_change"
    assert len(live.sockets) == 2
    assert result["changes"][0]["found"] == "in_read"


async def test_a_device_with_a_recent_message_is_not_reconciled(
    live, cloud, settings, clock, make_recording_server
):
    timings = dataclasses.replace(RECORD_FAST, refresh=0.05)
    async with Client(make_recording_server(recorder_timings=timings)):
        await started(settings)
        clock.advance(minutes=6)
        live.current.push(at_device(201, brightness=70))  # the cloud's record still says 40
        await eventually(lambda: lines_of(settings, "change"))
        clock.advance(minutes=2)
        reads = len(cloud.reads())
        await eventually(lambda: len(cloud.reads()) > reads + 1)  # a refresh or two
    assert [line["reason"] for line in lines_of(settings, "window_ended")] == ["server_stopped"]


async def test_new_removed_and_renamed_devices_are_followed(
    live, cloud, settings, clock, make_recording_server
):
    timings = dataclasses.replace(RECORD_FAST, refresh=0.05)
    async with Client(make_recording_server(recorder_timings=timings)) as client:
        await started(settings)
        cloud.switches.append(switch(206, "Loft Lamp", "D26HD", "table-lamp", 11))
        cloud.switches = [s for s in cloud.switches if s["id"] != 204]
        cloud.switch(201)["name"] = "Reading Lamp"
        await eventually(lambda: 206 in live.current.subscribed)
        clock.advance(minutes=1)
        live.current.push(at_device(206, power="ON"))
        live.current.push(at_device(204, power="ON"))  # removed: ignored
        live.current.push(at_device(201, power="OFF"))
        await eventually(lambda: len(lines_of(settings, "change")) == 2)
        result = await data(client, "history")
    assert [(c["device"], c["change"]) for c in result["changes"]] == [
        ("Reading Lamp", "off"),
        ("Loft Lamp", "on"),
    ]
    assert live.current.subscribed == [201, 202, 203, 204, 206]  # never twice
    assert len(live.sockets) == 1


async def test_a_window_ends_at_the_last_message_when_the_connection_drops(
    live, settings, clock, make_recording_server, sleep
):
    async with Client(make_recording_server()):
        await started(settings)
        clock.advance(seconds=40)
        live.current.push(KEEPALIVE)
        await eventually(lambda: _status_confirms(settings, "2026-03-10T21:20:40.000Z"))
        clock.advance(seconds=50)  # noticed later
        live.current.drop()
        await eventually(lambda: lines_of(settings, "window_ended"))
        await eventually(lambda: sleep.delays)
    first = lines_of(settings, "window_ended")[0]
    assert first == {
        "t": "2026-03-10T21:20:40.000Z",
        "type": "window_ended",
        "started": "2026-03-10T21:20:00.000Z",
        "reason": "connection_lost",
    }
    assert sleep.delays[0] == 5.0


async def test_silence_ends_the_window_at_the_last_message(
    live, settings, clock, make_recording_server, make_recorder_brand
):
    from leviton_mcp.server import build_server

    from .conftest import LIVE_FAST

    brand = make_recorder_brand(timings=dataclasses.replace(LIVE_FAST, silence=0.2))
    server = build_server(
        brand, settings, clock=clock, recording=True, sleep=lambda s: _hold(),
        recorder_timings=RECORD_FAST, monotonic=clock.monotonic,
    )  # fmt: skip
    async with Client(server):
        await started(settings)
        clock.advance(seconds=10)
        live.current.push(KEEPALIVE)
        await eventually(lambda: _status_confirms(settings, "2026-03-10T21:20:10.000Z"))
        clock.advance(minutes=5)
        await eventually(lambda: lines_of(settings, "window_ended"), limit=3)
    ended = lines_of(settings, "window_ended")[0]
    assert (ended["reason"], ended["t"]) == ("silent", "2026-03-10T21:20:10.000Z")
    assert live.sockets[0].closed_by_server


async def _hold() -> None:
    import asyncio

    await asyncio.Event().wait()
