"""Commands for lights, fans and appliances, through `turn_on`, `turn_off`,
`set_brightness` and `set_speed`, against the fake cloud.

The home is invented: step 1's devices plus a second dimmer, an on/off light, an
appliance on a dimmer, a second fan, and a name that repeats in two rooms.
"""

import asyncio
import json
import logging
from datetime import timedelta

import httpx2
import pytest
from fastmcp import Client

from leviton_mcp.leviton import client as client_module
from leviton_mcp.leviton.adapter import Timings

from .cloud import (
    CONNECT_HANG,
    FRESH_TOKEN,
    HANG,
    LOST,
    NO_POWER,
    NOT_JSON,
    OTHER_ID,
    SHOWS_OFF,
    TOKEN,
    Answered,
    is_confirmed,
    is_confirmed_switch_body,
    login_response,
    switch,
)
from .conftest import NOW, call, code_of, data, error
from .test_devices import write_overrides

STUDY_LAMP, DEN_FAN, DEN_HEARTH, PORCH_LIGHT = 201, 202, 203, 204
DESK, SHELF, HEATER, DEN_GLOBE, SUNROOM_GLOBE, SUNROOM_FAN = 205, 206, 207, 208, 209, 210
COMMAND_NAMES = ("turn_on", "turn_off", "set_brightness", "set_speed")

# The notes, written out from the spec rather than taken from the code.
ACCEPTED_NOTE = (
    "accepted means the cloud accepted every request sent for the device, and recorded is "
    "the device's state as the cloud's answer records it. The cloud records a command as soon "
    "as it accepts it, so neither shows whether the device itself acted on it, and "
    "list_devices shows the same record. Tell the owner the command was accepted, not that "
    "the device changed. If the owner needs to be sure, they can check the device. Do not "
    "resend on your own."
)
SAME_STATE_NOTE = (
    "same_state means the cloud's record already showed the requested state before the "
    "command (see before). The request was still sent, because the record can be out of "
    "date. It does not show what the device itself was doing."
)
RECORD_DIFFERS_NOTE = (
    "For the devices accepted with record_differs, the cloud accepted every request, but its "
    "answer records a different state from the one requested (see recorded). Tell the owner. "
    "Do not resend on your own."
)
RECORD_NOT_READABLE_NOTE = (
    "For the devices accepted with record_not_readable, the cloud accepted every request, but "
    "its answer could not be read, so what the cloud now records is not known. Read the "
    "device's state with list_devices, and tell the owner. Do not resend on your own."
)
UNKNOWN_NOTE = (
    "For the devices marked unknown, a request was sent but the cloud did not answer it "
    "(no_answer_from_cloud) or answered with an error of its own (cloud_error), so whether "
    "it was applied is not known. list_devices shows whether the cloud recorded it: read it "
    "before sending another command, and tell the owner. Do not resend on your own."
)
COULD_NOT_CONNECT_NOTE = (
    "The server could not connect to the cloud, so the request that failed to connect was "
    "not sent and changed nothing, and nothing was sent to the devices marked not_sent. "
    "The home's or the server's internet connection may be down: tell the owner."
)
OFFLINE_NOTE = "The cloud shows these devices offline, so nothing was sent to them."
UNKNOWN_NOTE_ALL = (
    "For the devices marked unknown, a request was sent but the cloud did not answer it "
    "(no_answer_from_cloud), answered with an error of its own (cloud_error), or answered "
    "with a status this server does not understand (answer_not_understood, see "
    "http_status), so whether it was applied is not known. list_devices shows whether the "
    "cloud recorded it: read it before sending another command, and tell the owner. Do not "
    "resend on your own."
)


LEVEL_COMMANDS = [  # to devices that are off
    ("set_brightness", {"device": "Study Desk Light", "brightness": 40}, DESK, {"brightness": 40}),
    ("set_speed", {"device": "Sunroom Fan", "speed": "low"}, SUNROOM_FAN, {"brightness": 25}),
]


@pytest.fixture(autouse=True)
def home(cloud):
    cloud.switches += [
        switch(DESK, "Study Desk Light", "D26HD", "bulb", 11, brightness=70),
        switch(SHELF, "Study Shelf Light", "D215S", "bulb", 11),
        switch(HEATER, "Sunroom Heater Plug", "D23LP", "plugin", 13, power="ON"),
        switch(DEN_GLOBE, "Corner Globe", "D26HD", "pendant", 12),
        switch(SUNROOM_GLOBE, "Corner Globe", "D26HD", "pendant", 13),
        switch(SUNROOM_FAN, "Sunroom Fan", "D24SF", "ceiling-fan", 13, brightness=75,
               min_level=25),
    ]  # fmt: skip
    cloud.switch(DEN_HEARTH)["customType"] = "fireplace"


def by_name(result: dict) -> dict[str, dict]:
    return {f"{d['room']}/{d['name']}": d for d in result["devices"]}


def notes(result: dict) -> set[str]:
    """The top-level notes present in a command result."""
    return {key for key in result if key.endswith("_note")}


def records(result: dict) -> list[tuple]:
    return [(d["outcome"], d.get("reason"), d.get("recorded", "absent")) for d in result["devices"]]


def patch_of(switch_id: int, body: dict) -> tuple:
    return ("PATCH", f"/api/IotSwitches/{switch_id}", body)


# --- targets ---------------------------------------------------------------------------


async def test_a_named_device_is_turned_off_and_accepted(cloud, client):
    result = await data(client, "turn_off", device="study lamp")
    assert result == {
        "command": "turn_off",
        "target": {"device": "Study Lamp", "room": "Study"},
        "devices": [{"name": "Study Lamp", "room": "Study", "kind": "light",
                     "outcome": "accepted", "before": {"state": "on", "brightness": 40},
                     "recorded": {"state": "off"}}],
        "counts": {"accepted": 1},
        "accepted_note": ACCEPTED_NOTE,
    }  # fmt: skip
    assert cloud.patches() == [(STUDY_LAMP, {"power": "OFF"})]
    assert cloud.switch(STUDY_LAMP)["power"] == "OFF"  # the cloud's record changed


async def test_a_kind_in_a_room_covers_only_that_kind_in_that_room(cloud, client):
    result = await data(client, "turn_off", kind="light", room="STUDY")
    assert result["target"] == {"kind": "light", "room": "Study"}
    assert [d["name"] for d in result["devices"]] == [
        "Study Desk Light", "Study Lamp", "Study Shelf Light"]  # fmt: skip
    assert cloud.patches() == [(DESK, {"power": "OFF"}), (STUDY_LAMP, {"power": "OFF"}),
                               (SHELF, {"power": "OFF"})]  # fmt: skip


async def test_a_kind_for_the_home_goes_room_by_room_then_by_name(cloud, client):
    result = await data(client, "turn_off", kind="light")
    assert result["target"] == {"kind": "light", "room": None}
    assert [(d["room"], d["name"]) for d in result["devices"]] == [
        ("Den", "Corner Globe"),
        ("Study", "Study Desk Light"),
        ("Study", "Study Lamp"),
        ("Study", "Study Shelf Light"),
        ("Sunroom", "Corner Globe"),
        ("Sunroom", "Porch Light"),
    ]
    assert [s for s, _ in cloud.patches()] == [DEN_GLOBE, DESK, STUDY_LAMP, SHELF, SUNROOM_GLOBE]


async def test_lights_never_include_an_appliance(client):
    result = await data(client, "turn_off", kind="light")
    assert not {"Den Hearth", "Sunroom Heater Plug"} & {d["name"] for d in result["devices"]}


async def test_appliances_include_open_flame_appliances(cloud, client):
    result = await data(client, "turn_off", kind="appliance")
    assert [(d["name"], d["kind"]) for d in result["devices"]] == [
        ("Den Hearth", "open_flame_appliance"),
        ("Sunroom Heater Plug", "appliance"),
    ]


async def test_open_flame_appliance_is_only_those(cloud, client):
    result = await data(client, "turn_off", kind="open_flame_appliance")
    assert [d["name"] for d in result["devices"]] == ["Den Hearth"]
    assert cloud.patches() == [(DEN_HEARTH, {"power": "OFF"})]


async def test_a_kind_override_moves_a_device_into_and_out_of_a_kind(settings, cloud, client):
    write_overrides(settings, {"sunroom heater plug": "light", "Den Hearth": "appliance"})
    lights = await data(client, "turn_off", kind="light", room="Sunroom")
    assert "Sunroom Heater Plug" in [d["name"] for d in lights["devices"]]
    assert code_of(await error(client, "turn_off", kind="open_flame_appliance")) == (
        "NO_MATCHING_DEVICES"
    )


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"room": "Den"},
        {"device": "Study Lamp", "kind": "light"},
        {"device": "Study Lamp", "kind": "light", "room": "Study"},
        {"device": ""},
        {"device": "   "},
        {"kind": "light", "room": " "},
    ],
)
async def test_any_other_form_is_invalid_and_nothing_is_read(cloud, client, arguments):
    text = await error(client, "turn_on", **arguments)
    assert code_of(text) == "INVALID_ARGUMENT"
    assert "`kind` alone for the whole home" in text
    assert cloud.sent == []


async def test_a_wrong_device_name_lists_the_real_names_and_sends_nothing(cloud, client):
    text = await error(client, "turn_on", device="Study Lamps")
    assert code_of(text) == "UNKNOWN_DEVICE"
    assert "Corner Globe, Den Fan, Den Hearth, Porch Light, Study Desk Light" in text
    assert cloud.patches() == []


async def test_a_wrong_device_name_in_a_room_lists_that_rooms_devices(client):
    text = await error(client, "turn_on", device="Study Lamp", room="Den")
    assert code_of(text) == "UNKNOWN_DEVICE"
    assert "The devices there are: Corner Globe, Den Fan, Den Hearth." in text


async def test_a_wrong_room_lists_the_rooms(cloud, client):
    text = await error(client, "turn_off", kind="light", room="Studio")
    assert code_of(text) == "UNKNOWN_ROOM" and "Den, Study, Sunroom" in text
    assert cloud.patches() == []


async def test_a_repeated_name_needs_its_room(cloud, client):
    text = await error(client, "turn_on", device="corner globe")
    assert code_of(text) == "AMBIGUOUS_NAME"
    assert "Den, Sunroom" in text and "Name the room too" in text
    result = await data(client, "turn_on", device="corner globe", room="sunroom")
    assert result["target"] == {"device": "Corner Globe", "room": "Sunroom"}
    assert cloud.patches() == [(SUNROOM_GLOBE, {"power": "ON"})]


async def test_two_devices_with_one_name_in_one_room(cloud, client):
    cloud.switch(SUNROOM_GLOBE)["residentialRoomId"] = 12
    text = await error(client, "turn_on", device="Corner Globe", room="Den")
    assert text == (
        "[AMBIGUOUS_NAME] Two devices in Den are named 'Corner Globe'. "
        "Rename one in the brand's app."
    )


async def test_a_kind_with_no_device_says_which_kinds_are_there(cloud, client):
    text = await error(client, "turn_on", kind="fan", room="Study")
    assert text == (
        "[NO_MATCHING_DEVICES] No device in Study is a fan. The kinds there are: light."
    )
    assert cloud.patches() == []


# --- what is sent ----------------------------------------------------------------------


async def test_a_command_returns_as_soon_as_the_cloud_answers(cloud, make_server):
    """With the real timings: nothing is waited for once the cloud has answered."""
    async with Client(make_server(timings=Timings())) as client:
        await data(client, "list_devices")  # the home is found once per process
        loop = asyncio.get_running_loop()
        started = loop.time()
        await data(client, "set_brightness", device="Study Desk Light", brightness=30)
        assert loop.time() - started < 0.5
    assert len(cloud.patches()) == 1


async def test_turning_on_a_fan_sends_power_only_and_shows_its_speed(cloud, client):
    result = await data(client, "turn_on", device="Sunroom Fan")
    assert cloud.patches() == [(SUNROOM_FAN, {"power": "ON"})]
    (fan,) = result["devices"]
    assert fan["before"] == {"state": "off", "speed": "high"}
    assert fan["recorded"] == {"state": "on", "speed": "high"}


async def test_a_brightness_to_a_light_that_is_off_is_one_request(cloud, client):
    """The spec's worked example: a lamp that is off, range 10 to 90, asked for 95."""
    cloud.switch(STUDY_LAMP)["power"] = "OFF"
    result = await data(client, "set_brightness", device="Study Lamp", brightness=95)
    assert [e for e in cloud.timeline if e[0] == "PATCH"] == [
        patch_of(STUDY_LAMP, {"brightness": 90})
    ]
    assert cloud.timeline.index(patch_of(STUDY_LAMP, {"brightness": 90})) > max(
        i for i, e in enumerate(cloud.timeline) if e[0] == "GET"
    )  # the fresh read comes first
    assert result["devices"] == [{
        "name": "Study Lamp", "room": "Study", "kind": "light", "outcome": "accepted",
        "before": {"state": "off"}, "recorded": {"state": "on", "brightness": 90},
        "brightness_set": 90,
        "brightness_note": "Study Lamp allows brightness 10 to 90, so 95 was set to 90.",
    }]  # fmt: skip
    assert result["counts"] == {"accepted": 1}
    assert result["requested"] == {"brightness": 95}
    assert notes(result) == {"accepted_note"}


async def test_a_light_whose_answer_shows_it_still_off_is_then_turned_on(cloud, client):
    cloud.level_leaves_off.add(DESK)  # a model that behaves unlike the two tested
    result = await data(client, "set_brightness", device="Study Desk Light", brightness=30)
    assert cloud.patches() == [(DESK, {"brightness": 30}), (DESK, {"power": "ON"})]
    (desk,) = result["devices"]
    assert (desk["outcome"], desk["recorded"]) == ("accepted", {"state": "on", "brightness": 30})
    assert desk["brightness_set"] == 30 and "note" not in desk


@pytest.mark.parametrize("answer", [NOT_JSON, NO_POWER, OTHER_ID, SHOWS_OFF])
async def test_a_first_answer_that_does_not_show_it_on_is_followed_by_power_on(
    cloud, client, answer
):
    cloud.patch_replies[DESK] = [answer]
    result = await data(client, "set_brightness", device="Study Desk Light", brightness=30)
    assert cloud.patches() == [(DESK, {"brightness": 30}), (DESK, {"power": "ON"})]
    (desk,) = result["devices"]
    assert desk["outcome"] == "accepted" and "reason" not in desk
    assert desk["recorded"] == {"state": "on", "brightness": 30}  # from the last answer


async def test_a_brightness_to_a_light_that_is_on_is_one_request(cloud, client):
    result = await data(client, "set_brightness", device="Study Lamp", brightness=50)
    assert cloud.patches() == [(STUDY_LAMP, {"brightness": 50})]
    assert result["devices"][0]["recorded"] == {"state": "on", "brightness": 50}


@pytest.mark.parametrize(
    ("requested", "sent", "note"),
    [
        (5, 10, "Study Lamp allows brightness 10 to 90, so 5 was set to 10."),
        (10, 10, None),
        (55, 55, None),
        (90, 90, None),
        (95, 90, "Study Lamp allows brightness 10 to 90, so 95 was set to 90."),
    ],
)
async def test_brightness_goes_to_the_nearest_allowed_value(cloud, client, requested, sent, note):
    result = await data(client, "set_brightness", device="Study Lamp", brightness=requested)
    assert cloud.patches() == [(STUDY_LAMP, {"brightness": sent})]
    (device,) = result["devices"]
    assert device["brightness_set"] == sent
    assert device.get("brightness_note") == note
    assert device["outcome"] == "accepted" and "reason" not in device


async def test_a_light_without_a_known_range_uses_1_to_100_and_says_so(cloud, client):
    del cloud.switch(DESK)["minLevel"]
    result = await data(client, "set_brightness", device="Study Desk Light", brightness=100)
    assert cloud.patches()[0] == (DESK, {"brightness": 100})
    assert "range is not known" in result["devices"][0]["brightness_note"]


@pytest.mark.parametrize("value", [0, 101, 50.5, "50", True, -3, None])
async def test_a_brightness_outside_1_to_100_is_invalid(cloud, client, value):
    text = await error(client, "set_brightness", device="Study Lamp", brightness=value)
    assert code_of(text) == "INVALID_ARGUMENT"
    assert cloud.sent == []


async def test_a_whole_number_written_with_a_point_is_accepted(cloud, client):
    await data(client, "set_brightness", device="Study Lamp", brightness=40.0)
    assert cloud.patches() == [(STUDY_LAMP, {"brightness": 40})]


SPEEDS = [("low", 25), ("medium", 50), ("high", 75), ("max", 100)]


@pytest.mark.parametrize(("speed", "level"), SPEEDS)
async def test_each_speed_to_a_fan_that_is_on_is_one_request(cloud, client, speed, level):
    result = await data(client, "set_speed", device="Den Fan", speed=speed)
    assert cloud.patches() == [(DEN_FAN, {"brightness": level})]
    (fan,) = result["devices"]
    assert fan["speed_set"] == speed
    assert fan["recorded"] == {"state": "on", "speed": speed}
    assert result["requested"] == {"speed": speed}


@pytest.mark.parametrize(("speed", "level"), SPEEDS)
async def test_each_speed_to_a_fan_that_is_off_is_one_request(cloud, client, speed, level):
    result = await data(client, "set_speed", device="Sunroom Fan", speed=speed)
    assert cloud.patches() == [(SUNROOM_FAN, {"brightness": level})]
    assert result["devices"][0]["recorded"] == {"state": "on", "speed": speed}


@pytest.mark.parametrize(("speed", "level"), SPEEDS)
async def test_a_fan_whose_answer_shows_it_still_off_is_then_turned_on(cloud, client, speed, level):
    cloud.level_leaves_off.add(SUNROOM_FAN)
    result = await data(client, "set_speed", device="Sunroom Fan", speed=speed)
    assert cloud.patches() == [(SUNROOM_FAN, {"brightness": level}),
                               (SUNROOM_FAN, {"power": "ON"})]  # fmt: skip
    assert result["devices"][0]["recorded"] == {"state": "on", "speed": speed}


async def test_each_devices_requests_go_together_in_order(cloud, client):
    cloud.level_leaves_off.add(DESK)
    await data(client, "set_brightness", kind="light", room="Study", brightness=95)
    assert cloud.patches() == [
        (DESK, {"brightness": 95}),
        (DESK, {"power": "ON"}),
        (STUDY_LAMP, {"brightness": 90}),
    ]


# --- before, recorded and same_state ---------------------------------------------------


async def test_before_is_shown_for_every_device_in_the_target(cloud, client):
    cloud.switch(DEN_FAN)["power"] = "OFF"
    result = await data(client, "set_speed", kind="fan", speed="low")
    devices = by_name(result)
    assert devices["Den/Den Fan"]["before"] == {"state": "off", "speed": "medium"}
    assert devices["Sunroom/Sunroom Fan"]["before"] == {"state": "off", "speed": "high"}
    lights = await data(client, "set_brightness", kind="light", room="Sunroom", brightness=60)
    porch, globe = lights["devices"][1], lights["devices"][0]
    assert (porch["outcome"], porch["before"]) == ("refused_offline", {"state": "off"})
    assert "recorded" not in porch and "same_state" not in porch
    assert globe["before"] == {"state": "off"}
    skipped = await data(client, "set_brightness", kind="light", room="Study", brightness=60)
    shelf = by_name(skipped)["Study/Study Shelf Light"]
    assert shelf == {"name": "Study Shelf Light", "room": "Study", "kind": "light",
                     "outcome": "skipped", "reason": "cannot_dim",
                     "before": {"state": "off"}}  # fmt: skip


async def test_a_fan_between_speeds_shows_the_nearest_with_the_note(cloud, client):
    cloud.switch(DEN_FAN)["brightness"] = 60
    result = await data(client, "set_speed", device="Den Fan", speed="medium")
    (fan,) = result["devices"]
    assert fan["before"] == {
        "state": "on",
        "speed": "medium",
        "speed_note": "The fan was last recorded between two speeds; this is the nearest speed.",
    }
    assert "same_state" not in fan  # recorded between speeds is not that speed exactly
    assert cloud.patches() == [(DEN_FAN, {"brightness": 50})]


@pytest.mark.parametrize(
    ("tool", "arguments", "switch_id", "body"),
    [
        ("turn_on", {"device": "Study Lamp"}, STUDY_LAMP, {"power": "ON"}),
        ("turn_off", {"device": "Den Hearth"}, DEN_HEARTH, {"power": "OFF"}),
        ("set_brightness", {"device": "Study Lamp", "brightness": 40}, STUDY_LAMP,
         {"brightness": 40}),
        ("set_speed", {"device": "Den Fan", "speed": "medium"}, DEN_FAN, {"brightness": 50}),
    ],
)  # fmt: skip
async def test_a_command_for_the_state_already_recorded_is_sent_and_marked(
    cloud, client, tool, arguments, switch_id, body
):
    result = await data(client, tool, **arguments)
    assert cloud.patches() == [(switch_id, body)]  # still sent
    (device,) = result["devices"]
    assert device["outcome"] == "accepted" and device["same_state"] is True
    assert result["same_state_note"] == SAME_STATE_NOTE
    assert notes(result) == {"accepted_note", "same_state_note"}


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("turn_on", {"device": "Study Desk Light"}),
        ("turn_off", {"device": "Study Lamp"}),
        ("set_brightness", {"device": "Study Lamp", "brightness": 41}),
        ("set_brightness", {"device": "Study Desk Light", "brightness": 70}),  # off at 70
        ("set_speed", {"device": "Den Fan", "speed": "high"}),
        ("set_speed", {"device": "Sunroom Fan", "speed": "high"}),  # off at high
    ],
)
async def test_a_command_for_another_state_is_not_marked(client, tool, arguments):
    result = await data(client, tool, **arguments)
    assert "same_state" not in result["devices"][0]
    assert "same_state_note" not in result


# --- plans -----------------------------------------------------------------------------


async def test_an_offline_device_is_refused_and_the_rest_go_ahead(cloud, client):
    result = await data(client, "turn_off", kind="light", room="Sunroom")
    devices = by_name(result)
    assert devices["Sunroom/Porch Light"]["outcome"] == "refused_offline"
    assert devices["Sunroom/Corner Globe"]["outcome"] == "accepted"
    assert cloud.patches() == [(SUNROOM_GLOBE, {"power": "OFF"})]
    assert result["offline_note"] == OFFLINE_NOTE
    assert result["counts"] == {"accepted": 1, "refused_offline": 1}
    assert notes(result) == {"accepted_note", "same_state_note", "offline_note"}


async def test_a_named_offline_device_is_refused(cloud, client):
    result = await data(client, "turn_on", device="Porch Light")
    assert result["devices"][0]["outcome"] == "refused_offline"
    assert cloud.patches() == []
    assert notes(result) == {"offline_note"}


async def test_all_offline_sends_nothing_and_does_not_count(cloud, client, clock):
    for record in cloud.switches:
        record["connected"] = False
    for _ in range(31):
        result = await data(client, "turn_off", kind="light")
        assert set(result["counts"]) == {"refused_offline"}
    assert cloud.patches() == []
    cloud.switch(STUDY_LAMP)["connected"] = True
    await data(client, "turn_off", device="Study Lamp")  # the cap was not used up


async def test_lights_that_cannot_dim_are_skipped_in_a_kind_target(cloud, client):
    result = await data(client, "set_brightness", kind="light", room="Study", brightness=60)
    shelf = by_name(result)["Study/Study Shelf Light"]
    assert (shelf["outcome"], shelf["reason"]) == ("skipped", "cannot_dim")
    assert SHELF not in {s for s, _ in cloud.patches()}


async def test_all_skipped_sends_nothing(cloud, client):
    cloud.switch(DESK)["connected"] = False
    cloud.switch(STUDY_LAMP)["connected"] = False
    result = await data(client, "set_brightness", kind="light", room="Study", brightness=60)
    assert result["counts"] == {"refused_offline": 2, "skipped": 1}
    assert cloud.patches() == []


async def test_a_fan_without_speeds_is_skipped_by_kind_and_refused_by_name(settings, client):
    write_overrides(settings, {"Study Desk Light": "fan"})
    result = await data(client, "set_speed", kind="fan", room="Study", speed="high")
    assert result["devices"][0]["outcome"] == "skipped"
    assert result["devices"][0]["reason"] == "no_speeds"
    text = await error(client, "set_speed", device="Study Desk Light", speed="high")
    assert text == "[UNSUPPORTED] 'Study Desk Light' turns only on and off; it has no speeds."


@pytest.mark.parametrize(
    ("device", "message"),
    [
        ("Study Shelf Light", "'Study Shelf Light' turns only on and off; it has no brightness."),
        ("Sunroom Heater Plug",
         "'Sunroom Heater Plug' is an appliance; brightness is only for lights."),
        ("Den Fan", "'Den Fan' is a fan; brightness is only for lights."),
    ],
)  # fmt: skip
async def test_brightness_to_a_named_device_that_cannot_take_it_is_unsupported(
    cloud, client, device, message
):
    assert await error(client, "set_brightness", device=device, brightness=50) == (
        f"[UNSUPPORTED] {message}"
    )
    assert cloud.patches() == []


async def test_speed_to_a_named_light_is_unsupported(cloud, client):
    text = await error(client, "set_speed", device="Study Lamp", speed="low")
    assert text == "[UNSUPPORTED] 'Study Lamp' is a light; speed is only for fans."


async def test_unsupported_comes_before_offline_for_a_named_device(cloud, client):
    cloud.switch(SHELF)["connected"] = False
    text = await error(client, "set_brightness", device="Study Shelf Light", brightness=50)
    assert code_of(text) == "UNSUPPORTED"


# --- outcomes --------------------------------------------------------------------------


async def test_an_answer_that_records_another_state_is_flagged(cloud, client):
    cloud.patch_replies[STUDY_LAMP] = [Answered(lambda record: {**record, "power": "ON"})]
    result = await data(client, "turn_off", device="Study Lamp")
    (lamp,) = result["devices"]
    assert (lamp["outcome"], lamp["reason"]) == ("accepted", "record_differs")
    assert lamp["recorded"] == {"state": "on", "brightness": 40}
    assert result["record_differs_note"] == RECORD_DIFFERS_NOTE
    assert notes(result) == {"accepted_note", "record_differs_note"}


async def test_an_answer_with_another_brightness_is_flagged_and_nothing_more_is_sent(cloud, client):
    cloud.patch_replies[STUDY_LAMP] = [Answered(lambda record: {**record, "brightness": 55})]
    result = await data(client, "set_brightness", device="Study Lamp", brightness=30)
    assert cloud.patches() == [(STUDY_LAMP, {"brightness": 30})]  # the answer shows it on
    (lamp,) = result["devices"]
    assert (lamp["outcome"], lamp["reason"]) == ("accepted", "record_differs")
    assert lamp["recorded"] == {"state": "on", "brightness": 55}


async def test_a_speed_answer_between_speeds_is_flagged(cloud, client):
    cloud.patch_replies[DEN_FAN] = [Answered(lambda record: {**record, "brightness": 60})]
    result = await data(client, "set_speed", device="Den Fan", speed="medium")
    (fan,) = result["devices"]
    assert (fan["outcome"], fan["reason"]) == ("accepted", "record_differs")
    assert fan["recorded"]["speed"] == "medium" and "speed_note" in fan["recorded"]


@pytest.mark.parametrize("answer", [NOT_JSON, NO_POWER, OTHER_ID])
async def test_an_answer_that_cannot_be_read_is_said_so(cloud, client, answer):
    cloud.patch_replies[STUDY_LAMP] = [answer]
    result = await data(client, "turn_off", device="Study Lamp")
    (lamp,) = result["devices"]
    assert (lamp["outcome"], lamp["reason"]) == ("accepted", "record_not_readable")
    assert lamp["recorded"] is None
    assert result["record_not_readable_note"] == RECORD_NOT_READABLE_NOTE
    assert notes(result) == {"accepted_note", "record_not_readable_note"}


async def test_two_answers_that_cannot_be_read(cloud, client):
    cloud.patch_replies[DESK] = [NOT_JSON, NO_POWER]
    result = await data(client, "set_brightness", device="Study Desk Light", brightness=30)
    assert len(cloud.patches()) == 2
    assert records(result) == [("accepted", "record_not_readable", None)]


@pytest.mark.parametrize("brightness", ["absent", None, 40.5, "40", True])
@pytest.mark.parametrize("switch_id", [STUDY_LAMP, DEN_FAN])
async def test_an_answer_without_a_whole_number_level_cannot_be_read(
    cloud, client, brightness, switch_id
):
    """A missing value is not a different value: never record_differs."""

    def answer(record):
        if brightness == "absent":
            return {k: v for k, v in record.items() if k != "brightness"}
        return {**record, "brightness": brightness}

    cloud.patch_replies[switch_id] = [Answered(answer)]
    result = await data(client, "turn_on", device="Study Lamp" if switch_id == STUDY_LAMP
                        else "Den Fan")  # fmt: skip
    assert records(result) == [("accepted", "record_not_readable", None)]
    assert notes(result) == {"accepted_note", "same_state_note", "record_not_readable_note"}


@pytest.mark.parametrize(("tool", "arguments", "switch_id", "body"), LEVEL_COMMANDS)
@pytest.mark.parametrize("brightness", ["absent", None, 40.5])
async def test_an_answer_showing_on_without_a_level_needs_no_power_on(
    cloud, client, tool, arguments, switch_id, body, brightness
):
    """C5: the follow-up is decided by the answer's power alone."""

    def answer(record):
        record = {**record, "power": "ON"}
        if brightness == "absent":
            return {k: v for k, v in record.items() if k != "brightness"}
        return {**record, "brightness": brightness}

    cloud.patch_replies[switch_id] = [Answered(answer)]
    result = await data(client, tool, **arguments)
    assert cloud.patches() == [(switch_id, body)]
    assert records(result) == [("accepted", "record_not_readable", None)]


@pytest.mark.parametrize(("tool", "arguments", "switch_id", "body"), LEVEL_COMMANDS)
async def test_an_answer_showing_off_without_a_level_gets_power_on(
    cloud, client, tool, arguments, switch_id, body
):
    cloud.patch_replies[switch_id] = [Answered(lambda record: {"id": record["id"], "power": "OFF"})]
    result = await data(client, tool, **arguments)
    assert cloud.patches() == [(switch_id, body), (switch_id, {"power": "ON"})]
    assert records(result)[0][:2] == ("accepted", None)


async def test_an_on_off_answer_needs_no_level(cloud, client):
    cloud.patch_replies[SHELF] = [
        Answered(lambda record: {k: v for k, v in record.items() if k != "brightness"})
    ]
    result = await data(client, "turn_on", device="Study Shelf Light")
    assert records(result) == [("accepted", None, {"state": "on"})]


@pytest.mark.parametrize("status", [202, 204, 302])
async def test_an_answer_with_another_success_or_redirect_status_is_unknown(cloud, client, status):
    """The request may have been applied: never reported as refused."""
    cloud.patch_replies[DESK] = [status]
    result = await data(client, "turn_on", kind="light", room="Study")
    assert cloud.patches() == [(DESK, {"power": "ON"})]
    desk, *rest = result["devices"]
    assert (desk["outcome"], desk["reason"], desk["http_status"]) == (
        "unknown", "answer_not_understood", status)  # fmt: skip
    assert [d["outcome"] for d in rest] == ["not_sent", "not_sent"]
    assert result["unknown_note"] == UNKNOWN_NOTE_ALL
    assert result["not_sent_note"] == (
        "The cloud gave an answer this server does not understand, so nothing was sent to the "
        "devices marked not_sent."
    )
    assert notes(result) == {"unknown_note", "not_sent_note"}


@pytest.mark.parametrize(("tool", "arguments", "switch_id", "body"), LEVEL_COMMANDS)
@pytest.mark.parametrize(
    ("status", "outcome"),
    [(500, "unknown"), (400, "failed"), (429, "failed"), (202, "unknown")],
)
async def test_nothing_follows_a_level_the_cloud_did_not_accept(
    cloud, client, tool, arguments, switch_id, body, status, outcome
):
    cloud.level_leaves_off.add(switch_id)  # a power-on would follow a 200 answer
    cloud.patch_replies[switch_id] = [status]
    result = await data(client, tool, **arguments)
    assert cloud.patches() == [(switch_id, body)]
    (device,) = result["devices"]
    assert (device["outcome"], device["http_status"]) == (outcome, status)
    assert "note" not in device and "recorded" not in device


@pytest.mark.parametrize("answer", [NOT_JSON, NO_POWER, OTHER_ID, SHOWS_OFF])
async def test_a_fans_first_answer_that_does_not_show_it_on_is_followed_by_power_on(
    cloud, client, answer
):
    cloud.patch_replies[SUNROOM_FAN] = [answer]
    result = await data(client, "set_speed", device="Sunroom Fan", speed="medium")
    assert cloud.patches() == [(SUNROOM_FAN, {"brightness": 50}), (SUNROOM_FAN, {"power": "ON"})]
    assert records(result) == [("accepted", None, {"state": "on", "speed": "medium"})]


@pytest.mark.parametrize("reply", [LOST, HANG, httpx2.ReadTimeout, httpx2.RemoteProtocolError])
async def test_a_request_without_an_answer_is_unknown(cloud, client, reply):
    cloud.patch_replies[DESK] = [reply]
    result = await data(client, "turn_on", kind="light", room="Study")
    assert cloud.patches() == [(DESK, {"power": "ON"})]
    assert records(result) == [
        ("unknown", "no_answer_from_cloud", "absent"),
        ("not_sent", None, "absent"),
        ("not_sent", None, "absent"),
    ]
    assert result["unknown_note"] == UNKNOWN_NOTE
    assert result["not_sent_note"] == (
        "The cloud did not answer a request, so nothing was sent to the devices marked not_sent."
    )
    assert notes(result) == {"unknown_note", "not_sent_note"}
    assert result["counts"] == {"unknown": 1, "not_sent": 2}


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_a_server_error_on_a_request_is_unknown_and_never_resent(cloud, client, status):
    cloud.patch_replies[DESK] = [status]
    result = await data(client, "turn_on", kind="light", room="Study")
    assert cloud.patches() == [(DESK, {"power": "ON"})]
    desk, *rest = result["devices"]
    assert (desk["outcome"], desk["reason"], desk["http_status"]) == (
        "unknown", "cloud_error", status)  # fmt: skip
    assert "recorded" not in desk
    assert [d["outcome"] for d in rest] == ["not_sent", "not_sent"]
    assert result["not_sent_note"] == (
        "The cloud answered a request with an error of its own, so nothing was sent to the "
        "devices marked not_sent."
    )
    assert notes(result) == {"unknown_note", "not_sent_note"}


@pytest.mark.parametrize("status", [400, 403, 404, 422])
async def test_a_refusal_for_one_device_does_not_stop_the_next(cloud, client, status):
    cloud.patch_replies[DESK] = [status]
    result = await data(client, "turn_off", kind="light", room="Study")
    devices = by_name(result)
    assert devices["Study/Study Desk Light"] == {
        "name": "Study Desk Light", "room": "Study", "kind": "light",
        "outcome": "failed", "reason": "cloud_refused", "http_status": status,
        "before": {"state": "off"}, "same_state": True}  # fmt: skip
    assert devices["Study/Study Lamp"]["outcome"] == "accepted"
    assert len(cloud.patches()) == 3
    assert notes(result) == {"accepted_note", "same_state_note"}


@pytest.mark.parametrize(
    ("reply", "outcome", "reason", "status", "why"),
    [
        (429, "failed", "rate_limited", 429, "The cloud started limiting requests"),
        (401, "failed", "sign_in_rejected", 401, "The cloud rejected the sign-in for a request"),
        (httpx2.ConnectError, "not_sent", "could_not_connect", None,
         "The server could not connect to the cloud"),
        (httpx2.ConnectTimeout, "not_sent", "could_not_connect", None,
         "The server could not connect to the cloud"),
    ],
)  # fmt: skip
async def test_a_stop_condition_leaves_the_rest_alone(
    cloud, client, reply, outcome, reason, status, why
):
    cloud.patch_replies[DESK] = [reply]
    result = await data(client, "turn_off", kind="light", room="Study")
    assert cloud.patches() == [(DESK, {"power": "OFF"})]
    first, *rest = result["devices"]
    assert (first["outcome"], first["reason"], first.get("http_status")) == (
        outcome, reason, status)  # fmt: skip
    assert [d["outcome"] for d in rest] == ["not_sent", "not_sent"]
    assert all("reason" not in d for d in rest)
    assert result["not_sent_note"] == (
        f"{why}, so nothing was sent to the devices marked not_sent."
    )
    expected = {"not_sent": 3} if outcome == "not_sent" else {outcome: 1, "not_sent": 2}
    assert result["counts"] == expected


@pytest.mark.parametrize("failure", [httpx2.ConnectError, httpx2.ConnectTimeout,
                                     httpx2.PoolTimeout, CONNECT_HANG])  # fmt: skip
async def test_a_request_that_could_not_connect_was_not_sent(cloud, client, failure):
    """CONNECT_HANG waits out every connect stage the request's own limits allow: they must
    end before the request's overall limit, or the request would be reported unknown."""
    cloud.patch_replies[STUDY_LAMP] = [failure]
    result = await data(client, "turn_off", device="Study Lamp")
    (device,) = result["devices"]
    assert (device["outcome"], device["reason"]) == ("not_sent", "could_not_connect")
    assert result["could_not_connect_note"] == COULD_NOT_CONNECT_NOTE
    assert notes(result) == {"could_not_connect_note", "not_sent_note"}
    assert "flame_warning" not in result and "recorded" not in device
    assert cloud.switch(STUDY_LAMP)["power"] == "ON"  # the cloud's record never changed


async def test_a_rejected_token_on_a_command_is_not_retried_and_signs_in_nowhere(
    cloud, settings, client
):
    cloud.patch_replies[STUDY_LAMP] = [401]
    result = await data(client, "turn_off", device="Study Lamp")
    assert result["devices"][0]["reason"] == "sign_in_rejected"
    assert cloud.patches() == [(STUDY_LAMP, {"power": "OFF"})]
    assert cloud.logins() == []
    assert settings.token_path.exists()  # the token is not discarded
    await data(client, "list_devices")
    assert cloud.logins() == []


# --- when the level was accepted and the request to turn on was not -----------------------


@pytest.mark.parametrize(("tool", "arguments", "switch_id", "word"), [
    ("set_brightness", {"device": "Study Desk Light", "brightness": 40}, DESK, "brightness"),
    ("set_speed", {"device": "Sunroom Fan", "speed": "low"}, SUNROOM_FAN, "speed"),
])  # fmt: skip
async def test_a_refused_turn_on_after_an_accepted_level(
    cloud, client, tool, arguments, switch_id, word
):
    cloud.level_leaves_off.add(switch_id)
    cloud.patch_replies[switch_id] = [200, 400]
    result = await data(client, tool, **arguments)
    assert len(cloud.patches()) == 2
    (device,) = result["devices"]
    assert (device["outcome"], device["reason"], device["http_status"]) == (
        "failed", "power_on_refused", 400)  # fmt: skip
    assert device["note"] == (
        f"The cloud accepted the {word}, but refused the request to turn the device on."
    )
    assert device["recorded"]["state"] == "off"  # from the accepted answer
    assert notes(result) == set()


async def test_a_turn_on_that_could_not_connect_after_a_brightness(cloud, client):
    cloud.level_leaves_off.add(DESK)
    cloud.patch_replies[DESK] = [200, httpx2.ConnectError]
    result = await data(client, "set_brightness", kind="light", room="Study", brightness=40)
    desk, lamp, shelf = result["devices"]
    assert (desk["outcome"], desk["reason"]) == ("failed", "turn_on_not_sent")
    assert desk["note"] == (
        "The cloud accepted the brightness, but the request to turn the device on could not "
        "be sent."
    )
    assert desk["recorded"] == {"state": "off"}
    assert lamp["outcome"] == "not_sent"  # the cloud is unreachable: the rest are left alone
    assert (shelf["outcome"], shelf["reason"]) == ("skipped", "cannot_dim")
    assert notes(result) == {"could_not_connect_note", "not_sent_note"}
    assert cloud.switch(DESK)["power"] == "OFF"


@pytest.mark.parametrize(("reply", "reason"), [(httpx2.ReadTimeout, "no_answer_from_cloud"),
                                               (503, "cloud_error")])  # fmt: skip
async def test_a_turn_on_without_an_answer_after_an_accepted_level(cloud, client, reply, reason):
    cloud.level_leaves_off.add(SUNROOM_FAN)
    cloud.patch_replies[SUNROOM_FAN] = [200, reply]
    result = await data(client, "set_speed", device="Sunroom Fan", speed="max")
    (fan,) = result["devices"]
    assert (fan["outcome"], fan["reason"]) == ("unknown", reason)
    assert fan["note"] == (
        "The cloud accepted the speed, but whether it applied the request to turn the device on "
        "is not known."
    )
    assert fan["recorded"] == {"state": "off", "speed": "max"}
    assert fan["speed_set"] == "max"
    assert notes(result) == {"unknown_note"}


# --- a sign-in needed in the middle of a command ----------------------------------------

EXPIRED = NOW + timedelta(days=60)  # past the cached token's life
REJECTED_LOGIN = (401, {"error": {"statusCode": 401}})
FRESH_READ = ("GET", "/api/Residences/4101/residentialRooms")  # the last GET of a fresh read


def expire_token_at(cloud, clock, event, *login_replies):
    """When *event* happens, the token expires, so the next request must sign in first,
    and the sign-in gets *login_replies*."""

    def hook(item):
        if item == event and clock.now != EXPIRED:
            clock.now = EXPIRED
            cloud.login_replies = list(login_replies)

    cloud.timeline.hooks.append(hook)


async def test_a_failed_sign_in_before_a_request_means_it_was_not_sent(cloud, clock, client):
    expire_token_at(cloud, clock, FRESH_READ, httpx2.ReadTimeout)
    result = await data(client, "turn_on", device="Den Hearth")
    assert cloud.patches() == []
    (device,) = result["devices"]
    assert (device["outcome"], device["reason"]) == ("not_sent", "sign_in_failed")
    assert "flame_warning" not in result and "flame_warning" not in device
    assert result["not_sent_note"] == (
        "The server could not sign in to send a request, so nothing was sent to the devices "
        "marked not_sent."
    )
    assert len(cloud.logins()) == 1


async def test_a_turn_on_that_could_not_be_sent_after_a_brightness(cloud, clock, client):
    cloud.level_leaves_off.add(DESK)
    expire_token_at(cloud, clock, patch_of(DESK, {"brightness": 40}), REJECTED_LOGIN)
    result = await data(client, "set_brightness", device="Study Desk Light", brightness=40)
    assert cloud.patches() == [(DESK, {"brightness": 40})]
    (device,) = result["devices"]
    assert (device["outcome"], device["reason"]) == ("failed", "turn_on_not_sent")
    assert device["brightness_set"] == 40
    assert device["note"] == (
        "The cloud accepted the brightness, but the request to turn the device on could not "
        "be sent."
    )


async def test_a_device_not_sendable_after_another_was_sent(cloud, clock, client):
    expire_token_at(cloud, clock, patch_of(DESK, {"power": "OFF"}), REJECTED_LOGIN)
    result = await data(client, "turn_off", kind="light", room="Study")
    assert cloud.patches() == [(DESK, {"power": "OFF"})]
    assert [(d["outcome"], d.get("reason")) for d in result["devices"]] == [
        ("accepted", None),
        ("not_sent", "sign_in_failed"),
        ("not_sent", None),
    ]


async def test_a_request_the_servers_own_guard_refuses_is_not_sent(cloud, client, monkeypatch):
    monkeypatch.setattr(client_module, "MAX_BRIGHTNESS", 50)
    result = await data(client, "set_brightness", device="Study Lamp", brightness=60)
    assert cloud.patches() == []
    assert records(result) == [("not_sent", "not_sendable", "absent")]
    assert result["not_sent_note"] == (
        "The server could not send a request (see the server log), so nothing was sent to the "
        "devices marked not_sent."
    )


async def test_a_sign_in_that_hangs_is_cut_off_at_the_request_limit(cloud, clock, client):
    expire_token_at(cloud, clock, FRESH_READ, HANG)
    started = asyncio.get_running_loop().time()
    result = await data(client, "turn_off", device="Study Lamp")
    assert asyncio.get_running_loop().time() - started < 2.5  # the shortened 10 s is 1 s
    assert result["devices"][0]["reason"] == "sign_in_failed"
    assert cloud.patches() == []


async def test_a_request_that_hangs_is_cut_off_at_the_request_limit(cloud, client):
    cloud.patch_replies[STUDY_LAMP] = [HANG]
    started = asyncio.get_running_loop().time()
    result = await data(client, "turn_off", kind="light", room="Study")
    assert asyncio.get_running_loop().time() - started < 2.5
    assert [(d["name"], d["outcome"]) for d in result["devices"]] == [
        ("Study Desk Light", "accepted"),
        ("Study Lamp", "unknown"),
        ("Study Shelf Light", "not_sent"),
    ]
    assert result["devices"][1]["reason"] == "no_answer_from_cloud"


# --- the flame warning -----------------------------------------------------------------

FLAME = (
    "Flame warning: Den Hearth is an open-flame appliance, and a command to turn it on was "
    "sent. Tell the owner."
)


async def test_turning_on_an_open_flame_appliance_carries_the_warning(client):
    result = await data(client, "turn_on", device="Den Hearth")
    assert result["devices"][0]["flame_warning"] is True
    assert result["flame_warning"] == FLAME


async def test_the_warning_follows_a_kind_override(cloud, settings, client):
    cloud.switch(DEN_HEARTH)["customType"] = "switch"
    write_overrides(settings, {"Sunroom Heater Plug": "open_flame_appliance",
                               "Den Hearth": "open_flame_appliance"})  # fmt: skip
    result = await data(client, "turn_on", kind="appliance")
    assert result["flame_warning"] == (
        "Flame warning: Den Hearth and Sunroom Heater Plug are open-flame appliances, and a "
        "command to turn them on was sent. Tell the owner."
    )


@pytest.mark.parametrize("reply", [LOST, 502, 400, 429, NOT_JSON, SHOWS_OFF])
async def test_the_warning_stands_whatever_the_outcome(cloud, client, reply):
    cloud.patch_replies[DEN_HEARTH] = [reply]
    result = await data(client, "turn_on", device="Den Hearth")
    assert result["devices"][0]["flame_warning"] is True
    assert result["flame_warning"] == FLAME


async def test_turning_one_off_gives_no_warning(client):
    result = await data(client, "turn_off", device="Den Hearth")
    assert "flame_warning" not in result and "flame_warning" not in result["devices"][0]


async def test_an_offline_or_unsent_open_flame_appliance_gets_no_warning(cloud, client):
    cloud.switch(DEN_HEARTH)["connected"] = False
    result = await data(client, "turn_on", kind="appliance")
    assert "flame_warning" not in result
    cloud.switch(DEN_HEARTH)["connected"] = True
    cloud.switch(DEN_GLOBE)["customType"] = "plugin"  # an appliance before the hearth
    cloud.patch_replies[DEN_GLOBE] = [429]
    result = await data(client, "turn_on", kind="appliance", room="Den")
    assert by_name(result)["Den/Den Hearth"]["outcome"] == "not_sent"
    assert "flame_warning" not in result


async def test_a_turn_on_that_could_not_connect_gives_no_warning(cloud, client):
    cloud.patch_replies[DEN_HEARTH] = [httpx2.ConnectError]
    result = await data(client, "turn_on", device="Den Hearth")
    assert result["devices"][0]["reason"] == "could_not_connect"
    assert "flame_warning" not in result and "flame_warning" not in result["devices"][0]


async def test_a_room_of_appliances_with_one_carries_the_warning(client):
    result = await data(client, "turn_on", kind="appliance", room="Den")
    assert result["flame_warning"] == FLAME


# --- the cap and the lock --------------------------------------------------------------


async def test_the_31st_command_in_a_minute_is_refused_and_sends_nothing(cloud, clock, client):
    for second in range(30):
        clock.now = NOW + timedelta(seconds=second)
        await data(client, "turn_off", kind="light")  # many devices, counted once
    sent = len(cloud.sent)
    clock.now = NOW + timedelta(seconds=47, milliseconds=500)
    text = await error(client, "turn_on", device="Study Lamp")
    assert text == (
        "[COMMAND_LIMIT] 30 commands were sent in the last minute. The server treats that as "
        "a runaway loop and sent nothing. The next command can be sent in 13 seconds. Tell "
        "the owner rather than retrying."
    )
    assert len(cloud.sent) == sent
    clock.now = NOW + timedelta(seconds=60)  # the first command leaves the window
    await data(client, "turn_on", device="Study Lamp")
    assert code_of(await error(client, "turn_on", device="Study Lamp")) == "COMMAND_LIMIT"


async def test_the_wait_is_at_least_one_second(clock, client):
    for _ in range(30):
        await data(client, "turn_off", device="Study Lamp")
    clock.now = NOW + timedelta(seconds=59, milliseconds=900)
    text = await error(client, "turn_off", device="Study Lamp")
    assert "can be sent in 1 second." in text


async def test_errors_reads_and_kind_changes_do_not_count(cloud, settings, clock, client):
    for _ in range(10):
        await call(client, "turn_on", device="Nobody")
        await call(client, "set_brightness", device="Study Shelf Light", brightness=5)
        await data(client, "list_devices")
        await data(client, "set_device_kind", device="Den Fan", kind="fan")
    for _ in range(30):
        await data(client, "turn_off", device="Study Lamp")
    assert code_of(await error(client, "turn_off", device="Study Lamp")) == "COMMAND_LIMIT"


async def test_a_command_that_fails_before_sending_does_not_count(cloud, clock, client):
    cloud.switch(SHELF)["id"] = "not-a-number"
    for _ in range(31):
        text = await error(client, "turn_on", device="Study Shelf Light")
        assert code_of(text) == "SERVICE_UNAVAILABLE"
    fresh = login_response(FRESH_TOKEN, created="2026-05-09T21:00:00.000Z")
    expire_token_at(cloud, clock, FRESH_READ, httpx2.ReadTimeout, (200, fresh))
    result = await data(client, "turn_on", device="Study Lamp")  # nothing could be sent
    assert result["devices"][0]["outcome"] == "not_sent"
    cloud.timeline.hooks.clear()
    for _ in range(30):
        await data(client, "turn_off", device="Study Lamp")
    assert code_of(await error(client, "turn_off", device="Study Lamp")) == "COMMAND_LIMIT"


async def test_the_servers_own_guard_runs_before_the_cap_counts(cloud, client, monkeypatch):
    """#4: a request the client's own guard refuses never uses up the cap."""
    monkeypatch.setattr(client_module, "MAX_BRIGHTNESS", 50)
    for _ in range(31):
        result = await data(client, "set_brightness", device="Study Lamp", brightness=60)
        assert records(result) == [("not_sent", "not_sendable", "absent")]
    assert cloud.patches() == []
    result = await data(client, "set_brightness", device="Study Lamp", brightness=45)
    assert result["devices"][0]["outcome"] == "accepted"
    assert cloud.patches() == [(STUDY_LAMP, {"brightness": 45})]


async def test_two_commands_run_one_after_the_other(cloud, client):
    await asyncio.gather(
        data(client, "turn_off", kind="light", room="Study"),
        data(client, "turn_on", device="Den Fan"),
    )
    steps = [e[0] for e in cloud.timeline if e[0] in ("GET", "PATCH")]
    runs = [m for i, m in enumerate(steps) if i == 0 or steps[i - 1] != m]
    # The home is found once; then each command reads fresh, then sends, never interleaved.
    assert runs == ["GET", "PATCH", "GET", "PATCH"]
    assert len(cloud.patches()) == 4


async def test_a_cancelled_command_frees_the_lock_and_is_never_resent(cloud, make_server):
    """A client may cancel a tool call while a request hangs: the next command runs at
    once, and the cancelled request is not sent again."""
    cloud.patch_replies[STUDY_LAMP] = [HANG]
    async with Client(make_server(timings=Timings())) as client:
        task = asyncio.create_task(call(client, "turn_off", device="Study Lamp"))
        await asyncio.wait_for(cloud.timeline.reached(patch_of(STUDY_LAMP, {"power": "OFF"})), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        result = await asyncio.wait_for(data(client, "turn_on", device="Den Fan"), 2)
    assert result["devices"][0]["outcome"] == "accepted"
    assert cloud.patches() == [(STUDY_LAMP, {"power": "OFF"}), (DEN_FAN, {"power": "ON"})]


# --- logging ---------------------------------------------------------------------------


async def test_a_command_logs_counts_but_no_names(cloud, client, caplog):
    cloud.patch_replies[SHELF] = [LOST]
    with caplog.at_level(logging.INFO, logger="leviton_mcp.server"):
        await data(client, "turn_off", kind="light", room="Study")
        await data(client, "turn_on", device="Porch Light")
    lines = [r.getMessage() for r in caplog.records if r.name == "leviton_mcp.server"]
    assert lines == [
        "Tool turn_off: called",
        "Tool turn_off: ok (accepted 2, unknown 1)",
        "Tool turn_on: called",
        "Tool turn_on: ok (refused_offline 1)",
    ]


async def test_a_command_uses_the_cached_token_throughout(cloud, client):
    await data(client, "turn_on", device="Study Lamp")
    assert {s.headers["authorization"] for s in cloud.sent} == {TOKEN}


# --- wording and requests across every outcome --------------------------------------------


async def run_every_outcome(cloud, clock, client, monkeypatch) -> list[dict]:
    """One command for each outcome, reason and flag."""
    results = []

    async def run(tool, **arguments):
        results.append(await data(client, tool, **arguments))

    await run("turn_on", device="Den Hearth")  # accepted, flame warning
    await run("turn_on", device="Study Lamp")  # same_state
    cloud.patch_replies[STUDY_LAMP] = [Answered(lambda record: {**record, "power": "ON"})]
    await run("turn_off", device="Study Lamp")  # record_differs
    cloud.patch_replies[DESK] = [NOT_JSON]
    await run("turn_off", device="Study Desk Light")  # record_not_readable
    cloud.patch_replies[DESK] = [LOST]
    await run("turn_on", kind="light", room="Study")  # no_answer_from_cloud, not_sent
    cloud.patch_replies[DEN_HEARTH] = [502]
    await run("turn_on", device="Den Hearth")  # cloud_error
    cloud.patch_replies[DESK] = [404]
    await run("turn_off", kind="light", room="Study")  # cloud_refused
    cloud.patch_replies[DESK] = [204]
    await run("turn_off", device="Study Desk Light")  # answer_not_understood
    cloud.patch_replies[DEN_GLOBE] = [429]
    await run("turn_on", device="Corner Globe", room="Den")  # rate_limited
    cloud.patch_replies[SUNROOM_GLOBE] = [401]
    await run("turn_on", device="Corner Globe", room="Sunroom")  # sign_in_rejected
    cloud.level_leaves_off |= {DESK, SUNROOM_FAN}
    cloud.switch(DESK)["power"] = "OFF"
    cloud.patch_replies[DESK] = [200, 400]
    await run("set_brightness", device="Study Desk Light", brightness=20)  # power_on_refused
    cloud.patch_replies[SUNROOM_FAN] = [200, httpx2.ConnectError]
    await run("set_speed", device="Sunroom Fan", speed="low")  # turn_on_not_sent
    cloud.patch_replies[SUNROOM_FAN] = [200, httpx2.ReadTimeout]
    await run("set_speed", device="Sunroom Fan", speed="medium")  # unknown turn-on
    await run("set_brightness", kind="light", room="Sunroom", brightness=50)  # refused_offline
    await run("set_brightness", kind="light", room="Study", brightness=50)  # skipped
    cloud.patch_replies[STUDY_LAMP] = [httpx2.ConnectError]
    await run("turn_off", device="Study Lamp")  # could_not_connect
    with monkeypatch.context() as narrowed:
        narrowed.setattr(client_module, "MAX_BRIGHTNESS", 10)
        await run("set_brightness", device="Study Lamp", brightness=60)  # not_sendable
    expire_token_at(cloud, clock, FRESH_READ, httpx2.ReadTimeout)
    await run("turn_on", device="Study Lamp")  # sign_in_failed
    return results


async def test_no_result_or_description_says_a_device_changed(cloud, clock, client, monkeypatch):
    results = await run_every_outcome(cloud, clock, client, monkeypatch)
    devices = [d for r in results for d in r["devices"]]
    assert {d["outcome"] for d in devices} == {
        "accepted", "unknown", "failed", "refused_offline", "skipped", "not_sent"}  # fmt: skip
    assert {d.get("reason") for d in devices} == {
        None, "record_differs", "record_not_readable", "no_answer_from_cloud", "cloud_error",
        "cloud_refused", "rate_limited", "sign_in_rejected", "power_on_refused",
        "turn_on_not_sent", "cannot_dim", "sign_in_failed", "could_not_connect", "not_sendable",
        "answer_not_understood",
    }  # fmt: skip
    assert {"same_state_note", "flame_warning"} <= {k for r in results for k in r}
    descriptions = [t.description for t in await client.list_tools() if t.name in COMMAND_NAMES]
    text = json.dumps(results) + " ".join(descriptions)
    for claim in ("confirmed", "unconfirmed", "turned_on", "succeeded"):
        assert claim not in text.lower(), claim


async def test_only_confirmed_requests_go_out_and_no_patch_twice(cloud, clock, client, monkeypatch):
    await run_every_outcome(cloud, clock, client, monkeypatch)
    for sent in cloud.sent:
        assert is_confirmed(sent.method, sent.path), (sent.method, sent.path)
        if sent.method == "PATCH":
            assert is_confirmed_switch_body(sent.body) and sent.query == {}
    assert {s.method for s in cloud.sent} == {"GET", "POST", "PATCH"}
    # The fake also records, and the cloud fixture fails on, any PATCH sent twice to one
    # switch with one body in a command.
