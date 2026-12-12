"""Devices, rooms, kinds and state, through the `list_devices` and `what_is_on` tools."""

import json
import os

import pytest
from fastmcp import Client

from leviton_mcp.leviton.icons import GENERIC_ICONS, ICON_KINDS

from .cloud import switch
from .conftest import code_of, data, error


async def test_list_devices_shows_every_device_with_room_kind_and_state(client):
    result = await data(client, "list_devices")
    assert result["count"] == 4
    assert [(d["room"], d["name"]) for d in result["devices"]] == [
        ("Den", "Den Fan"),
        ("Den", "Den Hearth"),
        ("Study", "Study Lamp"),
        ("Sunroom", "Porch Light"),
    ]
    lamp = result["devices"][2]
    assert lamp == {
        "name": "Study Lamp",
        "room": "Study",
        "kind": "light",
        "kind_source": "icon",
        "online": True,
        "state": "on",
        "control": "dimmer",
        "brightness": 40,
        "brightness_range": {"min": 10, "max": 90},
    }
    assert "last recorded" in result["note"]


LIGHT_ICONS = (
    "architect-lamp bulb led-bulb cabinet chandelier christmas-lights entryway-light "
    "eyeball-light flood-double flood-single floor-lamp flush-mount outdoor-lamp pendant "
    "recessed recessed-group sconce-indoor sconce-outdoor string-lights table-lamp "
    "torchiere-lamp track-lights tree uplight vanity walkway-lights"
).split()
APPLIANCE_ICONS = (
    "exhaust-fan coffee fountain garage gate gfci-outlet outdoor-plugin plugin receptacle pool "
    "straightener schlage-lock evse-charger battery-circuit breaker bridge load-center ldata lwhem"
).split()
# The spec's table, written out independently of the code's.
ICON_TABLE = (
    [(icon, "light") for icon in LIGHT_ICONS]
    + [(icon, "appliance") for icon in APPLIANCE_ICONS]
    + [("ceiling-fan", "fan"), ("fireplace", "open_flame_appliance")]
)
GENERIC = (
    "default switch dimmer motion-sensor modular-dimmer modular-switch voice-dimmer "
    "scene-controller-switch scene-controller-switch-no-load"
).split()


def one_device(cloud, **kwargs):
    defaults = {"switch_id": 301, "name": "Thing", "model": "D215S", "icon": "bulb", "room_id": 11}
    cloud.switches = [switch(**(defaults | kwargs))]


async def only_device(client) -> dict:
    result = await data(client, "list_devices")
    assert result["count"] == 1
    return result["devices"][0]


def test_the_icon_table_matches_the_spec():
    assert {**ICON_KINDS} == dict(ICON_TABLE)
    assert set(GENERIC_ICONS) == set(GENERIC)


@pytest.mark.parametrize(("icon", "kind"), ICON_TABLE)
async def test_each_icon_gives_its_kind(cloud, make_server, icon, kind):
    one_device(cloud, icon=icon)
    async with Client(make_server()) as client:
        device = await only_device(client)
    assert (device["kind"], device["kind_source"]) == (kind, "icon")


@pytest.mark.parametrize("icon", [*GENERIC, None, ""])
@pytest.mark.parametrize(("model", "kind"), [("D215S", "light"), ("D26HD", "light"),
                                              ("D24SF", "fan")])  # fmt: skip
async def test_a_generic_or_missing_icon_follows_the_default_rule(
    cloud, make_server, icon, model, kind
):
    one_device(cloud, icon=icon, model=model)
    async with Client(make_server()) as client:
        device = await only_device(client)
    assert (device["kind"], device["kind_source"]) == (kind, "default")


@pytest.mark.parametrize(("model", "kind"), [("D215S", "appliance"), ("D24SF", "fan")])
async def test_an_unknown_icon_is_an_appliance_never_a_light(cloud, make_server, model, kind):
    one_device(cloud, icon="hot-tub", model=model)
    async with Client(make_server()) as client:
        device = await only_device(client)
    assert (device["kind"], device["kind_source"]) == (kind, "default")


async def test_brightness_shows_only_for_dimmers_that_are_on(cloud, client):
    cloud.switches = [
        switch(1, "A Dimmer On", "D26HD", "bulb", 11, power="ON", brightness=55),
        switch(2, "B Dimmer Off", "D26HD", "bulb", 11, power="OFF", brightness=55),
        switch(3, "C Switch On", "D215S", "bulb", 11, power="ON", brightness=100),
    ]
    devices = (await data(client, "list_devices"))["devices"]
    assert devices[0]["brightness"] == 55
    assert devices[0]["brightness_range"] == {"min": 1, "max": 100}
    assert "brightness" not in devices[1] and devices[1]["brightness_range"]
    assert devices[2]["control"] == "on_off"
    assert "brightness" not in devices[2] and "brightness_range" not in devices[2]


@pytest.mark.parametrize(
    ("level", "speed", "exact"),
    [(25, "low", True), (50, "medium", True), (75, "high", True), (100, "max", True),
     (10, "low", False), (37, "low", False), (38, "medium", False), (60, "medium", False),
     (62, "medium", False), (63, "high", False), (87, "high", False), (88, "max", False)],
)  # fmt: skip
async def test_fan_levels_map_to_speeds(cloud, make_server, level, speed, exact):
    one_device(cloud, model="D24SF", icon="ceiling-fan", power="ON", brightness=level)
    async with Client(make_server()) as client:
        device = await only_device(client)
    assert device["control"] == "fan_speeds"
    assert device["speed"] == speed
    assert ("speed_note" in device) is not exact
    assert "brightness" not in device and "brightness_range" not in device


@pytest.mark.parametrize(("level", "speed", "exact"), [(75, "high", True), (60, "medium", False)])
async def test_a_fan_that_is_off_shows_the_speed_turning_it_on_uses(
    cloud, client, level, speed, exact
):
    one_device(cloud, model="D24SF", icon="ceiling-fan", power="OFF", brightness=level)
    device = await only_device(client)
    assert (device["state"], device["speed"]) == ("off", speed)
    assert ("speed_note" in device) is not exact
    assert (await data(client, "what_is_on"))["devices"] == []


async def test_offline_devices_are_flagged(client):
    devices = (await data(client, "list_devices"))["devices"]
    assert {d["name"]: d["online"] for d in devices}["Porch Light"] is False


async def test_deleted_devices_are_skipped_and_a_missing_room_is_no_room(cloud, client):
    cloud.switches = [
        switch(1, "Gone Lamp", "D26HD", "bulb", 11, deleted=True),
        switch(2, "Loose Lamp", "D26HD", "bulb", 999),
        switch(3, "Roomless Lamp", "D26HD", "bulb", None),
    ]
    result = await data(client, "list_devices")
    assert [(d["room"], d["name"]) for d in result["devices"]] == [
        ("No room", "Loose Lamp"),
        ("No room", "Roomless Lamp"),
    ]
    assert "No room" in result["rooms"]
    assert (await data(client, "list_devices", room="no room"))["count"] == 2


async def test_the_room_filter_ignores_case(client):
    result = await data(client, "list_devices", room="den")
    assert [d["name"] for d in result["devices"]] == ["Den Fan", "Den Hearth"]
    assert result["rooms"] == ["Den", "Study", "Sunroom"]


async def test_a_wrong_room_lists_the_real_rooms_and_picks_nothing(client):
    text = await error(client, "list_devices", room="Studio")
    assert code_of(text) == "UNKNOWN_ROOM"
    assert "Den, Study, Sunroom" in text


async def test_a_room_with_no_devices_is_an_empty_answer(cloud, client):
    cloud.rooms.append({"id": 14, "name": "Attic"})
    result = await data(client, "list_devices", room="ATTIC")
    assert result["devices"] == [] and result["count"] == 0


@pytest.mark.parametrize(
    ("kind", "names"),
    [
        ("light", ["Den Hearth", "Study Lamp", "Porch Light"]),
        ("fan", ["Den Fan"]),
        ("appliance", ["Den Hearth"]),
        ("open_flame_appliance", ["Den Hearth"]),
    ],
)
async def test_the_kind_filter(cloud, settings, client, kind, names):
    if kind != "light":
        write_overrides(settings, {"den hearth": "open_flame_appliance"})
    result = await data(client, "list_devices", kind=kind)
    assert [d["name"] for d in result["devices"]] == names


async def test_appliance_includes_open_flame_but_open_flame_narrows(cloud, settings, client):
    cloud.switches.append(switch(205, "Bath Fan", "D215S", "exhaust-fan", 11))
    write_overrides(settings, {"Den Hearth": "open_flame_appliance"})
    appliances = await data(client, "list_devices", kind="appliance")
    assert [(d["name"], d["kind"]) for d in appliances["devices"]] == [
        ("Den Hearth", "open_flame_appliance"),
        ("Bath Fan", "appliance"),
    ]
    flames = await data(client, "list_devices", kind="open_flame_appliance")
    assert [d["name"] for d in flames["devices"]] == ["Den Hearth"]


async def test_room_and_kind_filters_combine(client):
    result = await data(client, "list_devices", room="Den", kind="fan")
    assert [d["name"] for d in result["devices"]] == ["Den Fan"]


# --- what is on --------------------------------------------------------------------------


async def test_what_is_on_lists_only_devices_that_are_on(client):
    result = await data(client, "what_is_on")
    assert [d["name"] for d in result["devices"]] == ["Den Fan", "Study Lamp"]
    assert result["count"] == 2
    assert result["offline_devices"] == 1
    assert result["devices"][0]["speed"] == "medium"
    assert "last recorded" in result["note"]


async def test_what_is_on_in_one_room(client):
    result = await data(client, "what_is_on", room="sunroom")
    assert result["devices"] == [] and result["count"] == 0
    assert result["offline_devices"] == 1


async def test_what_is_on_refuses_a_wrong_room(client):
    assert code_of(await error(client, "what_is_on", room="Ballroom")) == "UNKNOWN_ROOM"


# --- kind overrides ----------------------------------------------------------------------


def write_overrides(settings, overrides, *, version=1, mode=0o600, raw=None):
    path = settings.kind_overrides_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw if raw is not None else json.dumps({"version": version,
                                                            "overrides": overrides}))  # fmt: skip
    os.chmod(path, mode)
    return path


async def test_an_override_wins_and_says_so(settings, client):
    write_overrides(settings, {"DEN HEARTH": "open_flame_appliance"})
    devices = {d["name"]: d for d in (await data(client, "list_devices"))["devices"]}
    assert devices["Den Hearth"]["kind"] == "open_flame_appliance"
    assert devices["Den Hearth"]["kind_source"] == "override"
    assert devices["Den Fan"]["kind_source"] == "icon"


async def test_an_override_matching_no_device_is_listed(settings, client):
    write_overrides(settings, {"Old Hearth": "open_flame_appliance", "Den Fan": "fan"})
    result = await data(client, "list_devices")
    assert result["unmatched_kind_overrides"] == ["Old Hearth"]


async def test_no_override_file_means_no_overrides(client):
    result = await data(client, "list_devices")
    assert result["unmatched_kind_overrides"] == []


@pytest.mark.parametrize(
    "case",
    ["not json", "wrong version", "unknown kind", "case twins", "exact twins", "shared",
     "group readable", "not an object", "no overrides"],
)  # fmt: skip
async def test_a_broken_override_file_is_refused(settings, cloud, client, case):
    if case == "not json":
        write_overrides(settings, {}, raw="{version: 1")
    elif case == "wrong version":
        write_overrides(settings, {"Den Hearth": "fan"}, version=2)
    elif case == "unknown kind":
        write_overrides(settings, {"Den Hearth": "fireplace"})
    elif case == "case twins":
        write_overrides(settings, {"Den Hearth": "fan", "den hearth": "light"})
    elif case == "exact twins":
        raw = '{"version": 1, "overrides": {"Den Hearth": "fan", "Den Hearth": "light"}}'
        write_overrides(settings, {}, raw=raw)
    elif case == "shared":
        write_overrides(settings, {"Den Hearth": "fan"}, mode=0o644)
    elif case == "group readable":
        write_overrides(settings, {"Den Hearth": "fan"}, mode=0o640)
    elif case == "not an object":
        write_overrides(settings, {}, raw="[1]")
    elif case == "no overrides":
        write_overrides(settings, {}, raw='{"version": 1}')
    for tool in ("list_devices", "what_is_on"):
        assert code_of(await error(client, tool)) == "CONFIG_INVALID", tool


async def test_the_override_file_is_read_again_on_every_call(settings, client):
    path = write_overrides(settings, {"Den Hearth": "fan"}, raw="broken")
    assert code_of(await error(client, "list_devices")) == "CONFIG_INVALID"
    write_overrides(settings, {"Den Hearth": "open_flame_appliance"})
    devices = {d["name"]: d for d in (await data(client, "list_devices"))["devices"]}
    assert devices["Den Hearth"]["kind"] == "open_flame_appliance"
    path.unlink()
    devices = {d["name"]: d for d in (await data(client, "list_devices"))["devices"]}
    assert devices["Den Hearth"]["kind"] == "light"
