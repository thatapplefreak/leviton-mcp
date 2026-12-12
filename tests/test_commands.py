"""Commands for lights, fans and appliances, through `turn_on`, `turn_off`,
`set_brightness` and `set_speed`, against the fake cloud and the fake live connection.

The home is invented: step 1's devices plus a second dimmer, an on/off light, an
appliance on a dimmer, a second fan, and a name that repeats in two rooms.
"""

import asyncio
import logging
from datetime import timedelta

import httpx2
import pytest

from .cloud import FRESH_TOKEN, HANG, LOST, TOKEN, login_response, switch
from .conftest import NOW, call, code_of, data, error
from .live import notification, report
from .test_devices import write_overrides

STUDY_LAMP, DEN_FAN, DEN_HEARTH, PORCH_LIGHT = 201, 202, 203, 204
DESK, SHELF, HEATER, DEN_GLOBE, SUNROOM_GLOBE, SUNROOM_FAN = 205, 206, 207, 208, 209, 210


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


def commands(cloud) -> list[tuple]:
    """The command requests and live connection events, in order."""
    return [e for e in cloud.timeline if e[0] in ("PATCH", "ws")]


# --- targets ---------------------------------------------------------------------------


async def test_a_named_device_is_turned_on_and_confirmed(cloud, live, client):
    result = await data(client, "turn_off", device="study lamp")
    assert result == {
        "command": "turn_off",
        "target": {"device": "Study Lamp", "room": "Study"},
        "devices": [{"name": "Study Lamp", "room": "Study", "kind": "light",
                     "outcome": "confirmed"}],
        "counts": {"confirmed": 1},
    }  # fmt: skip
    assert cloud.patches() == [(STUDY_LAMP, {"power": "OFF"})]
    assert cloud.switch(STUDY_LAMP)["power"] == "OFF"  # the cloud's record changed
    assert live.opened == 1 and live.closed == 1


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
async def test_any_other_form_is_invalid_and_nothing_is_read(cloud, live, client, arguments):
    text = await error(client, "turn_on", **arguments)
    assert code_of(text) == "INVALID_ARGUMENT"
    assert "`kind` alone for the whole home" in text
    assert cloud.sent == [] and live.opened == 0


async def test_a_wrong_device_name_lists_the_real_names_and_sends_nothing(cloud, live, client):
    text = await error(client, "turn_on", device="Study Lamps")
    assert code_of(text) == "UNKNOWN_DEVICE"
    assert "Corner Globe, Den Fan, Den Hearth, Porch Light, Study Desk Light" in text
    assert cloud.patches() == [] and live.opened == 0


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


async def test_turning_on_a_fan_sends_power_only(cloud, client):
    await data(client, "turn_on", device="Sunroom Fan")
    assert cloud.patches() == [(SUNROOM_FAN, {"power": "ON"})]


async def test_brightness_on_a_light_that_is_off_is_sent_before_power(cloud, client):
    result = await data(client, "set_brightness", device="Study Desk Light", brightness=30)
    assert commands(cloud) == [
        ("ws", "open"),
        ("ws", "sign-in"),
        ("ws", "subscribe", DESK),
        ("PATCH", f"/api/IotSwitches/{DESK}", {"brightness": 30}),
        ("PATCH", f"/api/IotSwitches/{DESK}", {"power": "ON"}),
        ("ws", "close"),
    ]
    assert cloud.timeline.index(("ws", "open")) > max(
        i for i, e in enumerate(cloud.timeline) if e[0] == "GET"
    )  # the fresh read comes first
    (device,) = result["devices"]
    assert device["brightness_set"] == 30 and device["turned_on"] is True
    assert "brightness_note" not in device
    assert result["requested"] == {"brightness": 30}


async def test_brightness_on_a_light_that_is_on_is_sent_alone(cloud, client):
    result = await data(client, "set_brightness", device="Study Lamp", brightness=50)
    assert cloud.patches() == [(STUDY_LAMP, {"brightness": 50})]
    assert "turned_on" not in result["devices"][0]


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


async def test_a_light_without_a_known_range_uses_1_to_100_and_says_so(cloud, client):
    del cloud.switch(DESK)["minLevel"]
    result = await data(client, "set_brightness", device="Study Desk Light", brightness=100)
    assert cloud.patches()[0] == (DESK, {"brightness": 100})
    assert "range is not known" in result["devices"][0]["brightness_note"]


@pytest.mark.parametrize("value", [0, 101, 50.5, "50", True, -3, None])
async def test_a_brightness_outside_1_to_100_is_invalid(cloud, live, client, value):
    text = await error(client, "set_brightness", device="Study Lamp", brightness=value)
    assert code_of(text) == "INVALID_ARGUMENT"
    assert cloud.sent == [] and live.opened == 0


async def test_a_whole_number_written_with_a_point_is_accepted(cloud, client):
    await data(client, "set_brightness", device="Study Lamp", brightness=40.0)
    assert cloud.patches() == [(STUDY_LAMP, {"brightness": 40})]


@pytest.mark.parametrize(("speed", "level"), [("low", 25), ("medium", 50), ("high", 75),
                                              ("max", 100)])  # fmt: skip
async def test_each_speed_is_sent_as_its_level(cloud, client, speed, level):
    result = await data(client, "set_speed", device="Den Fan", speed=speed)
    assert cloud.patches() == [(DEN_FAN, {"brightness": level})]  # the fan is on
    assert result["devices"][0]["speed_set"] == speed
    assert result["requested"] == {"speed": speed}


async def test_a_fan_that_is_off_is_set_then_turned_on(cloud, client):
    result = await data(client, "set_speed", device="Sunroom Fan", speed="low")
    assert [e for e in commands(cloud) if e[0] == "PATCH"] == [
        ("PATCH", f"/api/IotSwitches/{SUNROOM_FAN}", {"brightness": 25}),
        ("PATCH", f"/api/IotSwitches/{SUNROOM_FAN}", {"power": "ON"}),
    ]
    assert result["devices"][0]["turned_on"] is True


async def test_a_command_is_sent_even_when_the_device_already_looks_so(cloud, client):
    await data(client, "turn_on", device="Study Lamp")  # already on
    assert cloud.patches() == [(STUDY_LAMP, {"power": "ON"})]


async def test_each_devices_requests_go_together_in_order(cloud, client):
    await data(client, "set_brightness", kind="light", room="Study", brightness=95)
    assert cloud.patches() == [
        (DESK, {"brightness": 95}),
        (DESK, {"power": "ON"}),
        (STUDY_LAMP, {"brightness": 90}),
    ]


async def test_the_subscriptions_wait_before_the_first_request(cloud, live, client):
    await data(client, "turn_on", kind="light", room="Study")
    (socket,) = live.sockets
    assert socket.subscribed == {DESK, STUDY_LAMP, SHELF}
    first = next(s for s in cloud.sent if s.method == "PATCH")
    assert first.at - socket.subscribed_at >= 0.02  # the shortened 1-second pause


# --- plans -----------------------------------------------------------------------------


async def test_an_offline_device_is_refused_and_the_rest_go_ahead(cloud, live, client):
    result = await data(client, "turn_off", kind="light", room="Sunroom")
    devices = by_name(result)
    assert devices["Sunroom/Porch Light"]["outcome"] == "refused_offline"
    assert devices["Sunroom/Corner Globe"]["outcome"] == "confirmed"
    assert cloud.patches() == [(SUNROOM_GLOBE, {"power": "OFF"})]
    assert live.sockets[0].subscribed == {SUNROOM_GLOBE}
    assert result["offline_note"] == (
        "The cloud shows these devices offline, so nothing was sent to them."
    )
    assert result["counts"] == {"confirmed": 1, "refused_offline": 1}


async def test_a_named_offline_device_is_refused(cloud, live, client):
    result = await data(client, "turn_on", device="Porch Light")
    assert result["devices"][0]["outcome"] == "refused_offline"
    assert cloud.patches() == [] and live.opened == 0


async def test_all_offline_opens_nothing_and_does_not_count(cloud, live, client, clock):
    for record in cloud.switches:
        record["connected"] = False
    for _ in range(31):
        result = await data(client, "turn_off", kind="light")
        assert set(result["counts"]) == {"refused_offline"}
    assert cloud.patches() == [] and live.opened == 0
    cloud.switch(STUDY_LAMP)["connected"] = True
    await data(client, "turn_off", device="Study Lamp")  # the cap was not used up


async def test_lights_that_cannot_dim_are_skipped_in_a_kind_target(cloud, client):
    result = await data(client, "set_brightness", kind="light", room="Study", brightness=60)
    shelf = by_name(result)["Study/Study Shelf Light"]
    assert shelf == {"name": "Study Shelf Light", "room": "Study", "kind": "light",
                     "outcome": "skipped", "reason": "cannot_dim"}  # fmt: skip
    assert SHELF not in {s for s, _ in cloud.patches()}


async def test_all_skipped_sends_nothing(cloud, live, client):
    cloud.switch(DESK)["connected"] = False
    cloud.switch(STUDY_LAMP)["connected"] = False
    result = await data(client, "set_brightness", kind="light", room="Study", brightness=60)
    assert result["counts"] == {"refused_offline": 2, "skipped": 1}
    assert live.opened == 0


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
    cloud, live, client, device, message
):
    assert await error(client, "set_brightness", device=device, brightness=50) == (
        f"[UNSUPPORTED] {message}"
    )
    assert cloud.patches() == [] and live.opened == 0


async def test_speed_to_a_named_light_is_unsupported(cloud, client):
    text = await error(client, "set_speed", device="Study Lamp", speed="low")
    assert text == "[UNSUPPORTED] 'Study Lamp' is a light; speed is only for fans."


async def test_unsupported_comes_before_offline_for_a_named_device(cloud, client):
    cloud.switch(SHELF)["connected"] = False
    text = await error(client, "set_brightness", device="Study Shelf Light", brightness=50)
    assert code_of(text) == "UNSUPPORTED"


# --- outcomes --------------------------------------------------------------------------


async def test_a_silent_device_is_unconfirmed_with_the_note(live, client):
    live.scripts[STUDY_LAMP] = "silent"
    result = await data(client, "turn_off", device="Study Lamp")
    assert result["devices"][0]["outcome"] == "unconfirmed"
    assert result["devices"][0]["reason"] == "no_device_message"
    assert "the cloud accepted the command" in result["confirmation_note"]
    assert "Do not resend on your own" in result["confirmation_note"]
    assert "no_answer_note" not in result and "could_not_connect_note" not in result


async def test_a_message_after_the_command_does_not_confirm(live, client):
    live.scripts[STUDY_LAMP] = "after_close"
    result = await data(client, "turn_off", device="Study Lamp")
    assert result["devices"][0]["reason"] == "no_device_message"
    assert live.sockets[0].held  # it came, but only after the close


async def test_a_contradicting_device_message_is_unconfirmed(live, client):
    live.scripts[STUDY_LAMP] = "contradicts"
    result = await data(client, "turn_off", device="Study Lamp")
    assert result["devices"][0]["outcome"] == "unconfirmed"
    assert result["devices"][0]["reason"] == "device_reported_different_state"


async def test_the_clouds_echo_alone_never_confirms(live, client):
    live.scripts[STUDY_LAMP] = "silent"  # only the echo, with client_id, arrives
    result = await data(client, "turn_off", device="Study Lamp")
    assert result["devices"][0]["outcome"] == "unconfirmed"


async def test_messages_that_are_not_understood_are_ignored(live, client):
    live.extra_messages = [
        "not json",
        '{"type": "keepalive"}',
        "[1, 2]",
        '{"type": "mystery"}',
        report(STUDY_LAMP),  # before anything was sent: not this command's
        notification(STUDY_LAMP, {"rssi": -40}, model="IotWhem"),
    ]
    live.scripts[STUDY_LAMP] = "silent"
    result = await data(client, "turn_off", device="Study Lamp")
    assert result["devices"][0]["reason"] == "no_device_message"


@pytest.mark.parametrize("failure", ["refuse", "never_ready"])
async def test_without_a_live_connection_the_requests_are_still_sent(cloud, live, client, failure):
    setattr(live, failure, True)
    result = await data(client, "turn_off", kind="light", room="Study")
    assert len(cloud.patches()) == 3
    assert {d["reason"] for d in result["devices"]} == {"no_live_connection"}
    assert {d["outcome"] for d in result["devices"]} == {"unconfirmed"}
    assert "confirmation_note" in result
    assert all(s.subscribed == set() for s in live.sockets)


async def test_a_connection_that_drops_mid_command(cloud, live, client):
    live.drop_after = 1
    live.scripts[DESK] = "silent"
    result = await data(client, "turn_off", kind="light", room="Study")
    assert [d["outcome"] for d in result["devices"]] == ["unconfirmed"] * 3
    assert [d["reason"] for d in result["devices"]] == ["live_connection_lost"] * 3
    assert len(cloud.patches()) == 3


async def test_a_refusal_for_one_device_does_not_stop_the_next(cloud, client):
    cloud.patch_replies[DESK] = [500]
    result = await data(client, "turn_off", kind="light", room="Study")
    devices = by_name(result)
    assert devices["Study/Study Desk Light"] | {} == {
        "name": "Study Desk Light", "room": "Study", "kind": "light",
        "outcome": "failed", "reason": "cloud_refused", "http_status": 500}  # fmt: skip
    assert devices["Study/Study Lamp"]["outcome"] == "confirmed"
    assert len(cloud.patches()) == 3


@pytest.mark.parametrize(
    ("reply", "outcome", "reason", "why"),
    [
        (429, "failed", "rate_limited", "The cloud started limiting requests"),
        (401, "failed", "sign_in_rejected", "The cloud rejected the sign-in"),
        (httpx2.ReadTimeout, "unconfirmed", "no_answer_from_cloud", "did not answer"),
        (httpx2.ConnectError, "not_sent", "could_not_connect", "could not connect"),
        (httpx2.ConnectTimeout, "not_sent", "could_not_connect", "could not connect"),
    ],
)
async def test_a_stop_condition_leaves_the_rest_alone(cloud, client, reply, outcome, reason, why):
    cloud.patch_replies[DESK] = [reply]
    result = await data(client, "turn_off", kind="light", room="Study")
    assert cloud.patches() == [(DESK, {"power": "OFF"})]
    first, *rest = result["devices"]
    assert (first["outcome"], first["reason"]) == (outcome, reason)
    assert [d["outcome"] for d in rest] == ["not_sent", "not_sent"]
    assert all("reason" not in d for d in rest)
    assert why in result["not_sent_note"]
    expected = {"not_sent": 3} if outcome == "not_sent" else {outcome: 1, "not_sent": 2}
    assert result["counts"] == expected
    assert "http_status" not in first  # only a plain refusal carries the status


@pytest.mark.parametrize("failure", [httpx2.ConnectError, httpx2.ConnectTimeout,
                                     httpx2.PoolTimeout])  # fmt: skip
async def test_a_request_that_could_not_connect_was_not_sent(cloud, client, failure):
    cloud.patch_replies[STUDY_LAMP] = [failure]
    result = await data(client, "turn_off", device="Study Lamp")
    (device,) = result["devices"]
    assert (device["outcome"], device["reason"]) == ("not_sent", "could_not_connect")
    assert "changed nothing" in result["could_not_connect_note"]
    for claim in ("confirmation_note", "no_answer_note", "flame_warning"):
        assert claim not in result, claim
    assert "accepted" not in str(result)
    assert cloud.switch(STUDY_LAMP)["power"] == "ON"  # the cloud's record never changed


async def test_a_turn_on_that_could_not_connect_after_a_brightness(cloud, client):
    cloud.patch_replies[DESK] = [200, httpx2.ConnectError]
    result = await data(client, "set_brightness", kind="light", room="Study", brightness=40)
    desk, lamp, shelf = result["devices"]
    assert (desk["outcome"], desk["reason"]) == ("failed", "turn_on_not_sent")
    assert desk["note"] == (
        "The brightness was stored, but the request to turn the device on could not be sent."
    )
    assert "turned_on" not in desk
    assert lamp["outcome"] == "not_sent"  # the cloud is unreachable: the rest are left alone
    assert (shelf["outcome"], shelf["reason"]) == ("skipped", "cannot_dim")
    assert "could_not_connect_note" in result
    assert cloud.switch(DESK)["power"] == "OFF"


async def test_a_turn_on_that_could_not_connect_gives_no_flame_warning(cloud, client):
    cloud.patch_replies[DEN_HEARTH] = [httpx2.ConnectError]
    result = await data(client, "turn_on", device="Den Hearth")
    assert result["devices"][0]["reason"] == "could_not_connect"
    assert "flame_warning" not in result and "flame_warning" not in result["devices"][0]


async def test_a_request_without_an_answer_claims_nothing_was_accepted(cloud, live, client):
    live.scripts[DESK] = "silent"
    cloud.patch_replies[DESK] = [httpx2.ReadTimeout]
    result = await data(client, "turn_off", kind="light", room="Study")
    desk, *rest = result["devices"]
    assert (desk["outcome"], desk["reason"]) == ("unconfirmed", "no_answer_from_cloud")
    assert [d["outcome"] for d in rest] == ["not_sent", "not_sent"]
    assert result["no_answer_note"] == (
        "For the devices unconfirmed with no_answer_from_cloud, the request reached the "
        "network but the cloud did not answer, so whether the command was applied is not "
        "known. Read the device's state with list_devices before sending another command, "
        "and tell the owner. Do not resend on your own."
    )
    assert "confirmation_note" not in result
    assert "accepted" not in str(result)


async def test_a_turn_on_without_an_answer_is_not_reported_as_turned_on(cloud, live, client):
    live.scripts[DESK] = "silent"
    cloud.patch_replies[DESK] = [200, httpx2.ReadTimeout]
    result = await data(client, "set_brightness", device="Study Desk Light", brightness=40)
    (desk,) = result["devices"]
    assert desk["reason"] == "no_answer_from_cloud" and "turned_on" not in desk


async def test_a_device_with_no_answer_can_still_confirm(cloud, client):
    cloud.patch_replies[STUDY_LAMP] = [LOST]  # applied, but the answer never arrives
    result = await data(client, "turn_off", device="Study Lamp")
    assert result["devices"][0]["outcome"] == "confirmed"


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


async def test_a_refused_turn_on_after_an_accepted_brightness(cloud, client):
    cloud.patch_replies[DESK] = [200, 500]
    result = await data(client, "set_brightness", device="Study Desk Light", brightness=40)
    (device,) = result["devices"]
    assert (device["outcome"], device["reason"]) == ("failed", "turned_on_refused")
    assert device["brightness_set"] == 40 and "turned_on" not in device
    assert device["note"] == "The brightness was stored, but turning the device on was refused."
    assert len(cloud.patches()) == 2


async def test_no_request_is_ever_sent_twice_to_a_device(cloud, live, client):
    live.scripts = {DESK: "silent", STUDY_LAMP: "contradicts"}
    cloud.patch_replies = {SHELF: [500]}
    await data(client, "set_brightness", kind="light", brightness=50)
    await data(client, "turn_on", kind="light", room="Study")
    for command in (cloud.patches()[:5], cloud.patches()[5:]):
        assert len(command) == len(set(map(repr, command)))


# --- a sign-in needed in the middle of a command ----------------------------------------

EXPIRED = NOW + timedelta(days=60)  # past the cached token's life
REJECTED_LOGIN = (401, {"error": {"statusCode": 401}})


def expire_token_at(cloud, clock, event, *login_replies):
    """When *event* happens, the token expires, so the next request must sign in first,
    and the sign-in gets *login_replies*."""

    def hook(item):
        if item == event and clock.now != EXPIRED:
            clock.now = EXPIRED
            cloud.login_replies = list(login_replies)

    cloud.timeline.hooks.append(hook)


async def test_a_failed_sign_in_before_a_request_means_it_was_not_sent(cloud, clock, client):
    expire_token_at(cloud, clock, ("ws", "sign-in"), httpx2.ReadTimeout)
    result = await data(client, "turn_on", device="Den Hearth")
    assert cloud.patches() == []
    (device,) = result["devices"]
    assert (device["outcome"], device["reason"]) == ("not_sent", "sign_in_failed")
    assert "flame_warning" not in result and "flame_warning" not in device
    assert "could not sign in" in result["not_sent_note"]
    assert len(cloud.logins()) == 1


async def test_a_turn_on_that_could_not_be_sent_after_a_brightness(cloud, clock, client):
    expire_token_at(cloud, clock, ("PATCH", f"/api/IotSwitches/{DESK}", {"brightness": 40}),
                    REJECTED_LOGIN)  # fmt: skip
    result = await data(client, "set_brightness", device="Study Desk Light", brightness=40)
    assert cloud.patches() == [(DESK, {"brightness": 40})]
    (device,) = result["devices"]
    assert (device["outcome"], device["reason"]) == ("failed", "turn_on_not_sent")
    assert device["brightness_set"] == 40 and "turned_on" not in device
    assert device["note"] == (
        "The brightness was stored, but the request to turn the device on could not be sent."
    )


async def test_a_device_not_sendable_after_another_was_sent(cloud, clock, client):
    expire_token_at(cloud, clock, ("PATCH", f"/api/IotSwitches/{DESK}", {"power": "OFF"}),
                    REJECTED_LOGIN)  # fmt: skip
    result = await data(client, "turn_off", kind="light", room="Study")
    assert cloud.patches() == [(DESK, {"power": "OFF"})]
    assert [(d["outcome"], d.get("reason")) for d in result["devices"]] == [
        ("confirmed", None),
        ("not_sent", "sign_in_failed"),
        ("not_sent", None),
    ]
    assert result["not_sent_note"] == (
        "The server could not sign in to send a request, so nothing was sent to the devices "
        "marked not_sent."
    )


async def test_a_sign_in_that_hangs_is_cut_off_at_the_request_limit(cloud, clock, client):
    expire_token_at(cloud, clock, ("ws", "sign-in"), HANG)
    started = asyncio.get_running_loop().time()
    result = await data(client, "turn_off", device="Study Lamp")
    assert asyncio.get_running_loop().time() - started < 2.5  # the shortened 10 s is 1 s
    assert result["devices"][0]["reason"] == "sign_in_failed"
    assert cloud.patches() == []


async def test_a_request_that_hangs_is_cut_off_at_the_request_limit(cloud, client):
    cloud.patch_replies[STUDY_LAMP] = [HANG]
    result = await data(client, "turn_off", kind="light", room="Study")
    first, *rest = result["devices"]
    assert (first["name"], first["outcome"]) == ("Study Desk Light", "confirmed")
    assert [d["outcome"] for d in rest] == ["unconfirmed", "not_sent"]
    assert rest[0]["reason"] == "no_answer_from_cloud"


async def test_a_subscription_that_hangs_is_cut_off_at_the_ready_limit(cloud, live, client):
    live.hang_subscribe = True
    result = await data(client, "turn_off", device="Study Lamp")
    assert result["devices"][0]["reason"] == "no_live_connection"
    assert cloud.patches() == [(STUDY_LAMP, {"power": "OFF"})]
    assert live.closed == 1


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


@pytest.mark.parametrize("script", ["silent", "contradicts"])
async def test_the_warning_stands_when_unconfirmed(live, client, script):
    live.scripts[DEN_HEARTH] = script
    result = await data(client, "turn_on", device="Den Hearth")
    assert result["devices"][0]["outcome"] == "unconfirmed"
    assert result["flame_warning"] == FLAME


async def test_the_warning_stands_when_the_cloud_refused(cloud, client):
    cloud.patch_replies[DEN_HEARTH] = [500]
    result = await data(client, "turn_on", device="Den Hearth")
    assert result["devices"][0]["outcome"] == "failed"
    assert result["flame_warning"] == FLAME


async def test_turning_one_off_gives_no_warning(client):
    result = await data(client, "turn_off", device="Den Hearth")
    assert "flame_warning" not in result and "flame_warning" not in result["devices"][0]


async def test_an_offline_or_unsent_open_flame_appliance_gets_no_warning(cloud, client):
    cloud.switch(DEN_HEARTH)["connected"] = False
    result = await data(client, "turn_on", kind="appliance")
    assert "flame_warning" not in result
    cloud.switch(DEN_HEARTH)["connected"] = True
    cloud.patch_replies[DEN_HEARTH] = []
    cloud.switch(DEN_GLOBE)["customType"] = "plugin"  # an appliance before the hearth
    cloud.patch_replies[DEN_GLOBE] = [429]
    result = await data(client, "turn_on", kind="appliance", room="Den")
    assert by_name(result)["Den/Den Hearth"]["outcome"] == "not_sent"
    assert "flame_warning" not in result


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
    expire_token_at(cloud, clock, ("ws", "sign-in"), httpx2.ReadTimeout, (200, fresh))
    result = await data(client, "turn_on", device="Study Lamp")  # nothing could be sent
    assert result["devices"][0]["outcome"] == "not_sent"
    cloud.timeline.hooks.clear()
    for _ in range(30):
        await data(client, "turn_off", device="Study Lamp")
    assert code_of(await error(client, "turn_off", device="Study Lamp")) == "COMMAND_LIMIT"


async def test_two_commands_run_one_after_the_other(cloud, live, client):
    live.scripts = {DESK: "silent", STUDY_LAMP: "silent"}  # the first waits for its devices
    await asyncio.gather(
        data(client, "turn_off", kind="light", room="Study"),
        data(client, "turn_on", device="Den Fan"),
    )
    events = commands(cloud)
    opens = [i for i, e in enumerate(events) if e == ("ws", "open")]
    closes = [i for i, e in enumerate(events) if e == ("ws", "close")]
    assert len(opens) == 2 and opens[1] > closes[0]  # the second began after the first ended


# --- logging ---------------------------------------------------------------------------


async def test_a_command_logs_counts_and_the_live_connection_but_no_names(live, client, caplog):
    live.scripts[DESK] = "silent"
    with caplog.at_level(logging.INFO, logger="leviton_mcp.server"):
        await data(client, "turn_off", kind="light", room="Study")
        await data(client, "turn_on", device="Porch Light")
    lines = [r.getMessage() for r in caplog.records if r.name == "leviton_mcp.server"]
    assert lines == [
        "Tool turn_off: called",
        "Tool turn_off: ok (confirmed 2, unconfirmed 1; live connection opened)",
        "Tool turn_on: called",
        "Tool turn_on: ok (refused_offline 1; live connection not needed)",
    ]


async def test_a_command_uses_the_cached_token_throughout(cloud, live, client):
    await data(client, "turn_on", device="Study Lamp")
    assert {s.headers["authorization"] for s in cloud.sent} == {TOKEN}
    assert FRESH_TOKEN not in str(live.sockets[0].received)
