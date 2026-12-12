"""The occupancy tool: a fresh read of the cloud, with since when only the history
shows it without a gap."""

from fastmcp import Client

from .cloud import LANDING_LIGHT_ID, add_landing_light, switch
from .conftest import code_of, data, error, eventually, lines_of
from .live import at_device

NOTE = (
    "Occupancy is what the cloud last recorded for each device that reports it. Offline "
    "devices show their last known occupancy. since is given only when the history shows "
    "when it began."
)


async def test_no_device_reports_occupancy(client):
    result = await data(client, "occupancy")
    assert result == {
        "devices": [],
        "count": 0,
        "none_note": "No device in the home reports occupancy.",
    }


async def test_each_reporting_device_by_room_then_name(cloud, client):
    add_landing_light(cloud, occupied=True)
    cloud.switches.append(
        switch(206, "Den Sensor Light", "D2MSD", "recessed", 12, occupied=False,
               connected=False)
    )  # fmt: skip
    result = await data(client, "occupancy")
    assert result == {
        "devices": [
            {"device": "Den Sensor Light", "room": "Den", "occupancy": "empty", "online": False},
            {"device": "Landing Light", "room": "Landing", "occupancy": "occupied",
             "online": True},
        ],
        "count": 2,
        "note": NOTE,
    }  # fmt: skip


async def test_a_room_without_one_and_an_unknown_room(cloud, client):
    add_landing_light(cloud)
    result = await data(client, "occupancy", room="study")
    assert result["count"] == 0
    assert result["none_note"] == "No device in this room reports occupancy."
    message = await error(client, "occupancy", room="Attic")
    assert code_of(message) == "UNKNOWN_ROOM" and "Den, Landing, Study, Sunroom" in message
    landing = await data(client, "occupancy", room="LANDING")
    assert landing["count"] == 1


async def test_since_comes_from_the_history_while_monitoring_without_a_gap(
    live, cloud, settings, clock, make_recording_server
):
    add_landing_light(cloud)
    async with Client(make_recording_server()) as client:
        await eventually(lambda: lines_of(settings, "window_started"))
        before = await data(client, "occupancy")
        clock.advance(minutes=3)
        live.current.push(at_device(LANDING_LIGHT_ID, power="ON", occupied=True))
        await eventually(lambda: len(lines_of(settings, "change")) == 2)
        cloud.switch(LANDING_LIGHT_ID).update(power="ON", motionOccupied=True)
        clock.advance(minutes=2)
        after = await data(client, "occupancy")
        # The cloud's record disagrees with the history: no since.
        cloud.switch(LANDING_LIGHT_ID)["motionOccupied"] = False
        disagrees = await data(client, "occupancy")
        cloud.switch(LANDING_LIGHT_ID)["motionOccupied"] = True
        live.current.drop()  # a gap now: since can no longer be shown
        await eventually(lambda: lines_of(settings, "window_ended"))
        after_gap = await data(client, "occupancy")
    assert "since" not in before["devices"][0]  # the read shows it, the history does not
    assert after["devices"][0]["since"] == "2026-03-10T15:23:00-06:00"
    assert "since" not in disagrees["devices"][0]
    assert "since" not in after_gap["devices"][0]


async def test_the_occupancy_tool_reads_the_cloud_fresh(cloud, client):
    add_landing_light(cloud)
    await data(client, "occupancy")
    reads = len(cloud.reads())
    await data(client, "occupancy")
    assert len(cloud.reads()) > reads
