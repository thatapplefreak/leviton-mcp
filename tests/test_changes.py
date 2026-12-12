"""Which messages make a change, and what each change says."""

import json

from fastmcp import Client

from .cloud import LANDING_LIGHT_ID, add_landing_light
from .conftest import data, eventually, lines_of
from .live import (
    CHALLENGE,
    KEEPALIVE,
    at_device,
    housekeeping_only,
    notification,
    through_cloud,
)


async def run(live, settings, make_recording_server, messages, *, wait_for: int, **query):
    """Push *messages* once the window is open, then a marker change on the hearth, and
    return the history (without the marker) once all are recorded."""
    async with Client(make_recording_server()) as client:
        await eventually(lambda: lines_of(settings, "window_started"))
        for message in messages:
            live.current.push(message)
        live.current.push(at_device(203, power="ON"))  # the last change, as a fence
        await eventually(lambda: len(lines_of(settings, "change")) == wait_for + 1)
        result = await data(client, "history", **query)
    return [c for c in result["changes"] if c["device"] != "Den Hearth"]


def shape(changes):
    return [(c["device"], c["change"], c.get("brightness"), c.get("speed")) for c in changes]


async def test_on_off_brightness_and_speed(live, settings, make_recording_server):
    changes = await run(
        live,
        settings,
        make_recording_server,
        [
            at_device(201, brightness=55),
            at_device(201, power="OFF"),
            at_device(201, power="ON", brightness=30),
            at_device(202, brightness=75),
            at_device(202, power="OFF"),
        ],
        wait_for=5,
    )
    assert shape(reversed(changes)) == [
        ("Study Lamp", "brightness", 55, None),
        ("Study Lamp", "off", None, None),
        ("Study Lamp", "on", 30, None),
        ("Den Fan", "speed", None, "high"),
        ("Den Fan", "off", None, None),
    ]
    assert changes[-1]["previous"] == {"state": "on", "brightness": 40}


async def test_a_fan_level_between_speeds_is_snapped_and_noted(
    live, settings, make_recording_server
):
    (change,) = await run(
        live, settings, make_recording_server, [at_device(202, brightness=60)], wait_for=1
    )
    assert change["speed"] == "medium"
    assert change["speed_note"] == (
        "The fan was last recorded between two speeds; this is the nearest speed."
    )


async def test_turning_on_carries_the_level_it_already_had(live, settings, make_recording_server):
    changes = await run(
        live,
        settings,
        make_recording_server,
        [at_device(201, power="OFF"), at_device(201, power="ON")],
        wait_for=2,
    )
    assert changes[0]["change"] == "on" and changes[0]["brightness"] == 40


async def test_a_level_while_off_is_kept_silently(live, settings, make_recording_server):
    changes = await run(
        live,
        settings,
        make_recording_server,
        [at_device(201, power="OFF"), at_device(201, brightness=80), at_device(201, power="ON")],
        wait_for=2,
    )
    assert shape(reversed(changes)) == [
        ("Study Lamp", "off", None, None),
        ("Study Lamp", "on", 80, None),
    ]


async def test_repeats_housekeeping_and_other_messages_record_nothing(
    live, cloud, settings, make_recording_server
):
    changes = await run(
        live,
        settings,
        make_recording_server,
        [
            at_device(201, power="ON", brightness=40),  # what the baseline shows
            through_cloud(201, brightness=40),
            housekeeping_only(201),
            KEEPALIVE,
            "not json at all",
            json.dumps([1, 2]),
            notification(999, {"power": "OFF"}),  # not a device of the home
            notification(201, {"power": "OFF"}, event="deleted"),
            notification(201, {"power": "OFF"}, model="IotWhem"),
            notification(201, {"power": "off", "brightness": 400, "motionOccupied": "yes"}),
            notification("201", {"power": "OFF"}),
        ],
        wait_for=0,
    )
    assert changes == []


async def test_occupancy_changes_apart_from_power(live, cloud, settings, make_recording_server):
    add_landing_light(cloud, power="ON", occupied=True)
    changes = await run(
        live,
        settings,
        make_recording_server,
        [at_device(LANDING_LIGHT_ID, occupied=False), at_device(LANDING_LIGHT_ID, power="OFF")],
        wait_for=2,
        changes="occupancy",
    )
    (empty,) = changes
    assert empty["change"] == "empty"
    assert empty["previous"] == {"state": "on", "brightness": 60, "occupancy": "occupied"}


async def test_occupancy_first_seen_has_no_previous(live, cloud, settings, make_recording_server):
    """A device whose read showed no occupancy that then reports it."""
    cloud.switches[0]["model"] = "D2MSD"
    changes = await run(
        live, settings, make_recording_server, [at_device(201, occupied=True)], wait_for=1
    )
    assert changes[0]["change"] == "occupied" and changes[0]["previous"] is None


async def test_a_challenge_after_ready_ends_the_window(live, settings, make_recording_server):
    async with Client(make_recording_server()):
        await eventually(lambda: lines_of(settings, "window_started"))
        live.current.push(CHALLENGE)
        await eventually(lambda: lines_of(settings, "window_ended"))
    assert lines_of(settings, "window_ended")[0]["reason"] == "sign_in_withdrawn"
