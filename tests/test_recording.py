"""The always-on connection, seen from outside: the frames the fake live connection
receives, the requests the fake cloud receives, the history file and the tools."""

import stat

from fastmcp import Client

from .cloud import LANDING_LIGHT_ID, TOKEN, add_landing_light, login_response
from .conftest import NOW, data, eventually, lines_of
from .live import at_device

SWITCH_IDS = [201, 202, 203, 204]


async def window_open(client) -> dict:
    result = await data(client, "history")
    return result if result["monitoring"]["monitoring_now"] else None


async def test_a_recording_server_signs_in_subscribes_and_starts_a_window(
    live, cloud, settings, make_recording_server
):
    async with Client(make_recording_server()) as client:
        await eventually(lambda: lines_of(settings, "window_started"))
        result = await data(client, "history")
    socket = live.current
    assert live.urls == ["wss://socket.cloud.leviton.com"]
    assert socket.received[0] == {"token": login_response()}
    assert socket.received[1:] == [
        {"type": "subscribe", "subscription": {"modelName": "IotSwitch", "modelId": n}}
        for n in SWITCH_IDS
    ]
    # Read, then subscribe, then the baseline read: the window starts after it.
    reads = [s.path for s in cloud.reads() if s.path.endswith("/iotSwitches")]
    assert len(reads) == 2
    (started,) = lines_of(settings, "window_started")
    assert started["t"] == "2026-03-10T21:20:00.000Z"
    assert started["time_zone"] == "America/Denver"
    assert {b["name"] for b in started["baseline"]} == {
        "Study Lamp", "Den Fan", "Den Hearth", "Porch Light"
    }  # fmt: skip
    monitoring = result["monitoring"]
    assert monitoring["monitoring_now"] is True
    assert monitoring["recorder"] == "this_process"
    assert monitoring["windows"] == [
        {"start": "2026-03-10T15:20:00-06:00", "end": None, "end_reason": None}
    ]
    # Stopping the server closes the connection and ends the window.
    assert socket.closed_by_server
    (ended,) = lines_of(settings, "window_ended")
    assert ended["reason"] == "server_stopped"
    assert ended["started"] == started["t"]


async def test_the_history_files_are_private(live, settings, make_recording_server):
    async with Client(make_recording_server()) as client:
        await eventually(lambda: lines_of(settings, "window_started"))
        await data(client, "turn_on", device="Den Hearth")
    for path in (
        settings.history_path,
        settings.monitoring_status_path,
        settings.recorder_lock_path,
        settings.command_journal_path,
    ):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path.name
    assert stat.S_IMODE(settings.state_dir.stat().st_mode) == 0o700


async def test_a_change_made_at_the_device_is_recorded(
    live, cloud, settings, clock, make_recording_server
):
    add_landing_light(cloud)
    async with Client(make_recording_server()) as client:
        await eventually(lambda: lines_of(settings, "window_started"))
        clock.advance(minutes=5)
        live.current.push(at_device(LANDING_LIGHT_ID, power="ON", brightness=60, occupied=True))
        await eventually(lambda: len(lines_of(settings, "change")) == 2)
        result = await data(client, "history", room="landing")
    assert [c["change"] for c in result["changes"]] == ["occupied", "on"]
    occupied, on = result["changes"]
    assert on == {
        "at": "2026-03-10T15:25:00-06:00",
        "device": "Landing Light",
        "room": "Landing",
        "kind": "light",
        "change": "on",
        "brightness": 60,
        "previous": {"state": "off", "occupancy": "empty"},
        "source": "elsewhere",
        "via": "no_cloud_client",
    }
    assert occupied["previous"] == {"state": "on", "brightness": 60, "occupancy": "empty"}
    assert occupied["source"] == "elsewhere" and occupied["via"] == "no_cloud_client"
    assert "source_note" in result
    assert TOKEN not in str(result) and str(LANDING_LIGHT_ID) not in str(result)
    assert NOW  # the clock started at the shared test time
