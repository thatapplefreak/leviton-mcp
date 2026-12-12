"""Where a recorded change came from: this server, another cloud client, or no cloud
client. Told apart by the cloud client marker and the command journal."""

import json
import logging
import stat

from fastmcp import Client

from .cloud import switches
from .conftest import FAST, data, eventually, lines_of, no_op
from .live import at_device, through_cloud


def sources(settings) -> list[tuple[str, str, str | None]]:
    return [(c["change"], c["source"], c.get("via")) for c in lines_of(settings, "change")]


async def started(settings) -> None:
    await eventually(lambda: lines_of(settings, "window_started"))


async def test_the_echo_of_this_servers_command_is_this_server(
    live, settings, make_recording_server
):
    async with Client(make_recording_server()) as client:
        await started(settings)
        await data(client, "turn_on", device="Den Hearth")
        await data(client, "set_brightness", device="Study Lamp", brightness=70)
        await eventually(lambda: len(lines_of(settings, "change")) == 2)
        result = await data(client, "history")
    assert sources(settings) == [
        ("on", "this_server", "cloud_client"),
        ("brightness", "this_server", "cloud_client"),
    ]
    assert result["changes"][0]["source"] == "this_server"


async def test_a_command_from_a_stdio_process_counts_as_this_server(
    live, cloud, settings, clock, make_recording_server
):
    """A second server on the same state directory with recording off (stdio) journals its
    commands; the recorder in the first matches them."""
    from leviton_mcp.leviton import connect
    from leviton_mcp.server import build_server

    stdio = build_server(
        connect(
            settings,
            transport=cloud.transport(),
            clock=clock,
            env={},
            op_reader=no_op,
            timings=FAST,
        ),  # fmt: skip
        settings,
        clock=clock,
    )
    async with Client(make_recording_server()):
        await started(settings)
        async with Client(stdio) as other:
            await data(other, "turn_off", device="Study Lamp")
        await eventually(lambda: lines_of(settings, "change"))
    assert sources(settings) == [("off", "this_server", "cloud_client")]
    assert live.attempts == 1  # the stdio server opened nothing


async def test_an_echo_more_than_ten_seconds_late_is_elsewhere(
    live, settings, clock, make_recording_server
):
    live.echo = False
    async with Client(make_recording_server()) as client:
        await started(settings)
        await data(client, "turn_on", device="Den Hearth")
        clock.advance(seconds=10.5)
        live.current.push(through_cloud(203, power="ON"))
        await eventually(lambda: lines_of(settings, "change"))
    assert sources(settings) == [("on", "elsewhere", "cloud_client")]


async def test_an_echo_showing_another_value_is_elsewhere(live, settings, make_recording_server):
    live.echo = False
    async with Client(make_recording_server()) as client:
        await started(settings)
        await data(client, "set_brightness", device="Study Lamp", brightness=70)
        live.current.push(through_cloud(201, brightness=55))
        await eventually(lambda: lines_of(settings, "change"))
    assert sources(settings) == [("brightness", "elsewhere", "cloud_client")]


async def test_one_journal_entry_explains_one_change_only(live, settings, make_recording_server):
    async with Client(make_recording_server()) as client:
        await started(settings)
        await data(client, "turn_on", device="Den Hearth")
        await eventually(lambda: lines_of(settings, "change"))
        live.current.push(through_cloud(203, power="OFF"))
        live.current.push(through_cloud(203, power="ON"))
        await eventually(lambda: len(lines_of(settings, "change")) == 3)
    assert sources(settings) == [
        ("on", "this_server", "cloud_client"),
        ("off", "elsewhere", "cloud_client"),
        ("on", "elsewhere", "cloud_client"),
    ]


async def test_an_echo_of_a_same_state_command_uses_its_entry_up(
    live, settings, make_recording_server
):
    """The lamp is on already: the echo records nothing, but uses the entry, so a later
    change from another client is not taken for this server's."""
    async with Client(make_recording_server()) as client:
        await started(settings)
        await data(client, "turn_on", device="Study Lamp")
        live.current.push(through_cloud(201, power="OFF"))
        live.current.push(through_cloud(201, power="ON"))
        await eventually(lambda: len(lines_of(settings, "change")) == 2)
    assert sources(settings) == [
        ("off", "elsewhere", "cloud_client"),
        ("on", "elsewhere", "cloud_client"),
    ]


async def test_without_the_marker_it_came_without_a_cloud_client(
    live, settings, make_recording_server
):
    async with Client(make_recording_server()) as client:
        await started(settings)
        await data(client, "turn_on", device="Den Hearth")  # journaled, but no marker below
        live.echo = False
        live.current.push(at_device(201, power="OFF"))
        await eventually(lambda: len(lines_of(settings, "change")) == 2)
    assert sources(settings)[1] == ("off", "elsewhere", "no_cloud_client")


async def test_the_journal_holds_no_name_and_forgets_after_ten_minutes(
    live, settings, clock, make_recording_server
):
    async with Client(make_recording_server()) as client:
        await started(settings)
        await data(client, "turn_on", device="Den Hearth")
        clock.advance(minutes=11)
        await data(client, "turn_off", device="Den Hearth")
    lines = [json.loads(line) for line in settings.command_journal_path.read_text().splitlines()]
    assert lines == [{"t": "2026-03-10T21:31:00.000Z", "key": "203", "power": False}]


async def test_an_unwritable_journal_changes_nothing_about_a_command(
    live, cloud, settings, make_recording_server, caplog
):
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    settings.command_journal_path.mkdir()  # cannot be opened as a file
    async with Client(make_recording_server()) as client:
        await started(settings)
        with caplog.at_level(logging.WARNING):
            result = await data(client, "turn_on", device="Den Hearth")
        await eventually(lambda: lines_of(settings, "change"))
    assert result["devices"][0]["outcome"] == "accepted"
    assert cloud.patches() == [(203, {"power": "ON"})]
    assert sources(settings) == [("on", "elsewhere", "cloud_client")]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("sent-commands.jsonl could not be written" in w for w in warnings)
    assert not any(str(settings.state_dir) in w for w in warnings)


async def test_a_journal_others_can_read_is_not_used(live, cloud, settings, make_recording_server):
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    settings.command_journal_path.write_text("")
    settings.command_journal_path.chmod(0o644)
    async with Client(make_recording_server()) as client:
        await started(settings)
        result = await data(client, "turn_on", device="Den Hearth")
        await eventually(lambda: lines_of(settings, "change"))
    assert result["devices"][0]["outcome"] == "accepted"
    assert settings.command_journal_path.read_text() == ""
    assert stat.S_IMODE(settings.command_journal_path.stat().st_mode) == 0o644
    assert sources(settings) == [("on", "elsewhere", "cloud_client")]
    assert switches()  # the invented home is unchanged
