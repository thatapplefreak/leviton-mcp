"""Changing a kind override through `set_device_kind`, observed through the file on disk,
`list_devices` and the next command."""

import json
import os
import stat

import pytest

from .cloud import switch
from .conftest import code_of, data, error
from .test_devices import write_overrides


@pytest.fixture(autouse=True)
def home(cloud):
    cloud.switches += [
        switch(205, "Corner Globe", "D26HD", "pendant", 12),
        switch(206, "Corner Globe", "D26HD", "pendant", 13),
    ]


def on_disk(settings) -> dict:
    return json.loads(settings.kind_overrides_path.read_text())


def kinds(result: dict) -> dict[str, tuple[str, str]]:
    return {d["name"]: (d["kind"], d["kind_source"]) for d in result["devices"]}


async def test_setting_a_kind_writes_a_private_file_used_at_once(settings, cloud, live, client):
    result = await data(client, "set_device_kind", device="den hearth", kind="open_flame_appliance")
    assert result == {
        "device": "Den Hearth",
        "devices": [{"name": "Den Hearth", "room": "Den", "kind": "open_flame_appliance",
                     "kind_source": "override"}],
        "previous_kind": "light",
        "previous_kind_source": "default",
        "changed": True,
        "note": "Turning Den Hearth on will now return a flame warning.",
    }  # fmt: skip
    path = settings.kind_overrides_path
    assert path.read_text() == (
        '{\n  "version": 1,\n  "overrides": {\n    "Den Hearth": "open_flame_appliance"\n  }\n}\n'
    )
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    listed = await data(client, "list_devices")
    assert kinds(listed)["Den Hearth"] == ("open_flame_appliance", "override")
    command = await data(client, "turn_on", kind="open_flame_appliance")
    assert [d["name"] for d in command["devices"]] == ["Den Hearth"]
    assert "flame_warning" in command
    assert cloud.patches() == [(203, {"power": "ON"})]
    assert live.opened == 1  # for the command only, never for the kind change


async def test_changing_and_removing_an_override(settings, client):
    write_overrides(settings, {"Den Hearth": "open_flame_appliance"})
    result = await data(client, "set_device_kind", device="Den Hearth", kind="appliance")
    assert (result["previous_kind"], result["previous_kind_source"]) == (
        "open_flame_appliance", "override")  # fmt: skip
    assert result["note"] == "Turning Den Hearth on will no longer return a flame warning."
    assert on_disk(settings)["overrides"] == {"Den Hearth": "appliance"}
    result = await data(client, "set_device_kind", device="Den Hearth", kind="no_override")
    assert result["devices"] == [{"name": "Den Hearth", "room": "Den", "kind": "light",
                                  "kind_source": "default"}]  # fmt: skip
    assert result["changed"] is True and "note" not in result
    assert on_disk(settings) == {"version": 1, "overrides": {}}


async def test_every_other_entry_is_kept_and_the_file_is_sorted(settings, client):
    write_overrides(settings, {"porch light": "appliance", "Old Hearth": "open_flame_appliance",
                               "DEN HEARTH": "fan", "attic fan": "fan"})  # fmt: skip
    await data(client, "set_device_kind", device="Den Hearth", kind="appliance")
    assert list(on_disk(settings)["overrides"].items()) == [
        ("attic fan", "fan"),
        ("Den Hearth", "appliance"),  # the entry differing only in case is replaced
        ("Old Hearth", "open_flame_appliance"),
        ("porch light", "appliance"),
    ]


async def test_an_unmatched_override_can_be_removed(settings, client):
    write_overrides(settings, {"Old Hearth": "open_flame_appliance", "Den Fan": "fan"})
    result = await data(client, "set_device_kind", device="old hearth", kind="no_override")
    assert result["device"] == "Old Hearth" and result["devices"] == []
    assert result["previous_kind"] == "open_flame_appliance"
    assert on_disk(settings)["overrides"] == {"Den Fan": "fan"}


async def test_an_unmatched_override_cannot_be_set(settings, client):
    write_overrides(settings, {"Old Hearth": "open_flame_appliance"})
    text = await error(client, "set_device_kind", device="Old Hearth", kind="light")
    assert code_of(text) == "UNKNOWN_DEVICE"


async def test_an_unknown_name_writes_nothing_and_lists_the_names(settings, client):
    text = await error(client, "set_device_kind", device="Den Hearthh", kind="light")
    assert code_of(text) == "UNKNOWN_DEVICE"
    assert "Corner Globe, Den Fan, Den Hearth, Porch Light, Study Lamp" in text
    assert not settings.kind_overrides_path.exists()
    write_overrides(settings, {"Old Hearth": "fan"})
    text = await error(client, "set_device_kind", device="Gone", kind="no_override")
    assert "Overrides that match no device: Old Hearth" in text


@pytest.mark.parametrize("raw", ['{"version": 1, "overrides": {"Den Hearth": "stove"}}',
                                 "{not json\n  kept as typed"])  # fmt: skip
async def test_a_broken_file_is_refused_and_left_byte_for_byte(settings, cloud, client, raw):
    path = write_overrides(settings, {}, raw=raw)
    before = path.read_bytes()
    text = await error(client, "set_device_kind", device="Den Hearth", kind="light")
    assert code_of(text) == "CONFIG_INVALID"
    assert path.read_bytes() == before
    assert cloud.sent == []


async def test_no_change_means_no_write(settings, client):
    raw = '{"version": 1,\n "overrides": {"den hearth": "fan"}}'  # hand formatted
    path = write_overrides(settings, {}, raw=raw)
    result = await data(client, "set_device_kind", device="Den Hearth", kind="fan")
    assert result["changed"] is False
    result = await data(client, "set_device_kind", device="Den Fan", kind="no_override")
    assert result["changed"] is False
    assert path.read_text() == raw


async def test_devices_sharing_a_name_all_take_the_kind(settings, client):
    result = await data(client, "set_device_kind", device="corner globe", kind="appliance")
    assert [(d["room"], d["kind"]) for d in result["devices"]] == [
        ("Den", "appliance"), ("Sunroom", "appliance")]  # fmt: skip
    assert on_disk(settings)["overrides"] == {"Corner Globe": "appliance"}


async def test_a_blank_name_is_invalid(cloud, client):
    assert code_of(await error(client, "set_device_kind", device=" ", kind="fan")) == (
        "INVALID_ARGUMENT"
    )
    assert cloud.sent == []


async def test_a_file_that_cannot_be_written_is_an_internal_error(settings, client):
    path = settings.kind_overrides_path
    path.parent.mkdir(parents=True, exist_ok=True)
    os.mkdir(path.with_name(f".{path.name}.{os.getpid()}.tmp"))  # the temporary file's place
    text = await error(client, "set_device_kind", device="Den Hearth", kind="fan")
    assert text == "[INTERNAL] Kind override file kind-overrides.json could not be written."
    assert not path.exists()
