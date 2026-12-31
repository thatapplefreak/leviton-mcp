"""The history tool: inputs, errors, notes, times, retention, and the files it reads.

Most tests here write an invented history file and ask a server with recording off (as
stdio builds it), so no recorder runs; the last ones run the recorder."""

import json
import logging
import stat
from datetime import UTC, datetime, timedelta

import pytest
from fastmcp import Client

from leviton_mcp.history_tools import (
    BETWEEN_NOTE,
    GAPS_NOTE,
    NEVER_NOTE,
    OCCUPANCY_NOTE,
    OCCUPANCY_ONLY_WITH_POWER_NOTE,
    RETENTION_NOTE,
    SOURCE_NOTE,
)

from .conftest import NOW, code_of, data, error, eventually, lines_of

ZONE = "America/Denver"


def t(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def device(key: str, name: str, room: str, kind: str = "light") -> dict:
    return {"key": key, "name": name, "room": room, "kind": kind}


LAMP = device("201", "Study Lamp", "Study")
FAN = device("202", "Den Fan", "Den", "fan")
HEARTH = device("203", "Den Hearth", "Den")
OTHER_LAMP = device("301", "Study Lamp", "Den")  # same name, another room


def started(at: datetime, devices=(LAMP, FAN, HEARTH)) -> dict:
    return {
        "t": t(at),
        "type": "window_started",
        "time_zone": ZONE,
        "baseline": [{**d, "control": "dimmer", "record": {"on": False}} for d in devices],
    }


def ended(at: datetime, start: datetime, reason: str = "connection_lost") -> dict:
    return {"t": t(at), "type": "window_ended", "started": t(start), "reason": reason}


def change(at: datetime, dev: dict, what: str, **extra) -> dict:
    return {
        "t": t(at),
        "type": "change",
        "device": dev,
        "change": what,
        "previous": {"on": what != "on"},
        "source": "elsewhere",
        "via": "no_cloud_client",
        "found": "live",
        **extra,
    }


def write(settings, *items, raw: str = "") -> None:
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    settings.history_path.write_text("".join(json.dumps(i) + "\n" for i in items) + raw)
    settings.history_path.chmod(0o600)


HOUR = timedelta(hours=1)


@pytest.fixture
def day(settings):
    """A window from 20 hours ago to 2 hours ago, then one from an hour ago, still open in
    the file (no recorder runs, so it is shown as stopped unexpectedly)."""
    w1, w1_end, w2 = NOW - 20 * HOUR, NOW - 2 * HOUR, NOW - HOUR
    write(
        settings,
        started(w1),
        change(w1 + HOUR, LAMP, "on", brightness=40),
        change(w1 + 2 * HOUR, FAN, "on", speed="medium", speed_exact=True),
        change(w1 + 3 * HOUR, HEARTH, "on"),
        change(w1 + 3 * HOUR, HEARTH, "occupied", previous={"on": True, "occupied": False}),
        ended(w1_end, w1),
        started(w2),
        change(
            w2 + timedelta(minutes=10), LAMP, "off", previous={"on": True, "brightness": 40}
        ),  # fmt: skip
    )


async def test_the_default_period_is_the_last_24_hours_with_its_gaps(day, client):
    result = await data(client, "history")
    assert result["period"] == {
        "since": "2026-03-09T15:20:00-06:00",
        "until": "2026-03-10T15:20:00-06:00",
    }
    assert [c["change"] for c in result["changes"]] == ["off", "occupied", "on", "on", "on"]
    assert result["count"] == 5 and result["truncated"] is False
    monitoring = result["monitoring"]
    assert monitoring["monitored"] == "part"
    assert monitoring["gaps"] == [
        {"from": "2026-03-09T15:20:00-06:00", "to": "2026-03-09T19:20:00-06:00"},
        {"from": "2026-03-10T13:20:00-06:00", "to": "2026-03-10T14:20:00-06:00"},
        {"from": "2026-03-10T14:30:00-06:00", "to": "2026-03-10T15:20:00-06:00"},
    ]
    assert monitoring["windows"][1] == {
        "start": "2026-03-10T14:20:00-06:00",
        "end": "2026-03-10T14:30:00-06:00",
        "end_reason": "stopped_unexpectedly",
    }
    assert monitoring["recorder"] == "none" and monitoring["monitoring_now"] is False
    assert result["retention"] == {"device_changes_days": 90, "occupancy_days": 7}
    assert result["gaps_note"] == GAPS_NOTE
    assert result["source_note"] == SOURCE_NOTE
    assert result["occupancy_only_with_power_note"] == OCCUPANCY_ONLY_WITH_POWER_NOTE
    for absent in ("never_note", "between_note", "occupancy_note", "retention_note",
                   "unreadable_lines"):  # fmt: skip
        assert absent not in result, absent


async def test_a_change_is_shown_in_local_time_with_what_it_was_before(day, client):
    result = await data(client, "history", device="study lamp")
    assert result["changes"] == [
        {
            "at": "2026-03-10T14:30:00-06:00",
            "device": "Study Lamp",
            "room": "Study",
            "kind": "light",
            "change": "off",
            "previous": {"state": "on", "brightness": 40},
            "source": "elsewhere",
            "via": "no_cloud_client",
        },
        {
            "at": "2026-03-09T20:20:00-06:00",
            "device": "Study Lamp",
            "room": "Study",
            "kind": "light",
            "change": "on",
            "brightness": 40,
            "previous": {"state": "off"},
            "source": "elsewhere",
            "via": "no_cloud_client",
        },
    ]


async def test_times_without_an_offset_are_the_homes_local_time(day, client):
    result = await data(client, "history", since="2026-03-09T21:00", until="2026-03-09T22:30")
    assert [c["at"] for c in result["changes"]] == [
        "2026-03-09T22:20:00-06:00",
        "2026-03-09T22:20:00-06:00",
        "2026-03-09T21:20:00-06:00",
    ]
    assert result["monitoring"]["monitored"] == "all"
    assert result["monitoring"]["gaps"] == [] and "gaps_note" not in result
    utc = await data(client, "history", since="2026-03-10T03:00Z", until="2026-03-10T04:30Z")
    assert utc["count"] == 3


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"changes": "state"}, ["off", "on", "on", "on"]),
        ({"changes": "occupancy"}, ["occupied"]),
        ({"room": "DEN"}, ["occupied", "on", "on"]),
        ({"kind": "fan"}, ["on"]),
        ({"kind": "light", "room": "Den"}, ["occupied", "on"]),
        ({"limit": 2}, ["off", "occupied"]),
    ],
)
async def test_filters(day, client, arguments, expected):
    result = await data(client, "history", **arguments)
    assert [c["change"] for c in result["changes"]] == expected
    if "limit" in arguments:
        assert result["truncated"] is True and result["count"] == 2


async def test_the_kind_filter_follows_an_override_set_after_the_change(day, client):
    await data(client, "set_device_kind", device="Den Hearth", kind="open_flame_appliance")
    result = await data(client, "history", kind="appliance")
    assert [(c["device"], c["kind"]) for c in result["changes"]] == [
        ("Den Hearth", "open_flame_appliance"),
        ("Den Hearth", "open_flame_appliance"),
    ]
    assert (await data(client, "history", kind="light"))["count"] == 2


@pytest.mark.parametrize(
    ("arguments", "code", "text"),
    [
        ({"device": "Den Fan", "kind": "fan"}, "INVALID_ARGUMENT", "not both"),
        ({"since": "yesterday"}, "INVALID_ARGUMENT", "ISO 8601"),
        ({"until": "10/03/2026"}, "INVALID_ARGUMENT", "ISO 8601"),
        ({"since": "2026-03-10T12:00", "until": "2026-03-10T11:00"}, "INVALID_ARGUMENT",
         "since is after until"),
        ({"device": " "}, "INVALID_ARGUMENT", "empty"),
        ({"device": "Den Lamp"}, "UNKNOWN_DEVICE", "Den Fan, Den Hearth, Study Lamp"),
        ({"room": "Attic"}, "UNKNOWN_ROOM", "Den, Study"),
        ({"device": "Study Lamp", "room": "Den"}, "UNKNOWN_DEVICE", "Den Fan, Den Hearth"),
    ],
)  # fmt: skip
async def test_errors(day, client, arguments, code, text):
    message = await error(client, "history", **arguments)
    assert code_of(message) == code
    assert text in message


@pytest.mark.parametrize("limit", [0, 501])
async def test_the_limit_is_1_to_500(day, client, limit):
    assert (await client.call_tool("history", {"limit": limit}, raise_on_error=False)).is_error


async def test_two_devices_sharing_a_name_need_the_room(settings, client):
    write(settings, started(NOW - HOUR, (LAMP, OTHER_LAMP)),
          change(NOW - HOUR / 2, OTHER_LAMP, "on"))  # fmt: skip
    message = await error(client, "history", device="Study Lamp")
    assert code_of(message) == "AMBIGUOUS_NAME" and "Den, Study" in message
    result = await data(client, "history", device="Study Lamp", room="den")
    assert [(c["room"], c["change"]) for c in result["changes"]] == [("Den", "on")]


async def test_with_nothing_recorded_it_says_so_and_checks_no_names(settings, client):
    result = await data(client, "history", device="Anything")
    assert result["changes"] == [] and result["count"] == 0
    assert result["never_note"] == NEVER_NOTE
    assert result["monitoring"]["monitored"] == "none"
    assert result["monitoring"]["windows"] == []
    assert result["monitoring"]["recorder"] == "none"
    assert not settings.history_path.exists()


async def test_changes_found_after_the_fact_show_between(settings, client):
    write(
        settings,
        started(NOW - 3 * HOUR),
        ended(NOW - 2 * HOUR, NOW - 3 * HOUR),
        started(NOW - HOUR),
        {
            "t": t(NOW - HOUR), "type": "change", "device": LAMP, "change": "on",
            "previous": {"on": False}, "source": "unknown", "found": "at_reconnect",
            "between": {"from": t(NOW - 2 * HOUR), "to": t(NOW - HOUR)},
        },
    )  # fmt: skip
    result = await data(client, "history")
    (found,) = result["changes"]
    assert found["at"] is None
    assert found["between"] == {
        "from": "2026-03-10T13:20:00-06:00",
        "to": "2026-03-10T14:20:00-06:00",
    }
    assert found["found"] == "at_reconnect" and found["source"] == "unknown"
    assert result["between_note"] == BETWEEN_NOTE


async def test_retention_is_applied_on_every_read(settings, client):
    old_start = NOW - timedelta(days=100)
    write(
        settings,
        started(old_start),  # reaches into the last 90 days: kept
        change(NOW - timedelta(days=91), LAMP, "on"),
        change(NOW - timedelta(days=89), LAMP, "off"),
        change(NOW - timedelta(days=8), HEARTH, "occupied"),
        change(NOW - timedelta(days=6), HEARTH, "empty"),
    )
    result = await data(client, "history", since="2025-01-01T00:00")
    assert [c["change"] for c in result["changes"]] == ["empty", "off"]
    assert result["period"]["since"] == "2025-12-10T14:20:00-07:00"  # 90 days back
    assert result["retention_note"] == RETENTION_NOTE
    assert result["occupancy_note"] == OCCUPANCY_NOTE
    # The window began before the 90 days and is still open in the file with no recorder
    # running: it is shown as ended at its last change.
    assert result["monitoring"]["windows"] == [
        {
            "start": "2025-11-30T14:20:00-07:00",
            "end": "2026-03-04T14:20:00-07:00",
            "end_reason": "stopped_unexpectedly",
        }
    ]
    assert result["monitoring"]["gaps"] == [
        {"from": "2026-03-04T14:20:00-07:00", "to": "2026-03-10T15:20:00-06:00"}
    ]
    occupancy_only = await data(client, "history", changes="state", since="2026-03-01T00:00")
    assert "occupancy_note" not in occupancy_only
    assert "occupancy_only_with_power_note" not in occupancy_only


async def test_unreadable_lines_are_skipped_and_counted(settings, client):
    write(
        settings,
        started(NOW - HOUR),
        change(NOW - HOUR / 2, LAMP, "on"),
        {"t": t(NOW - HOUR / 3), "type": "change", "device": LAMP},  # incomplete
        {"t": "yesterday", "type": "window_started"},
        {"t": t(NOW - HOUR / 4), "type": "mystery"},
        # A line torn by a crash, ended by the next write; then one being written now.
        raw='[1, 2]\n{"t": "2026-03-10T20:00:00.000Z", "type": "chan\n'
        '{"t": "2026-03-10T21:00:00.000Z", "type": "chan',
    )
    result = await data(client, "history")
    assert result["count"] == 1
    # The line still being written (no newline yet) is not counted: another process may be
    # in the middle of writing it.
    assert result["unreadable_lines"] == 5


async def test_a_history_file_others_can_read_is_refused(day, settings, client, tmp_path):
    settings.history_path.chmod(0o644)
    message = await error(client, "history")
    assert message == (
        "[CONFIG_INVALID] History file history.jsonl is readable by others. Make it private: "
        "chmod 600 history.jsonl"
    )
    assert str(tmp_path) not in message


async def test_a_history_file_that_cannot_be_read(settings, client):
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    settings.history_path.mkdir(mode=0o700)  # a directory cannot be read as a file
    message = await error(client, "history")
    assert message == "[CONFIG_INVALID] History file history.jsonl cannot be read."


# --- with the recorder ------------------------------------------------------------------


async def test_the_recorder_does_not_record_into_a_file_others_can_read(
    live, settings, make_recording_server, caplog
):
    write(settings, started(NOW - HOUR), ended(NOW - HOUR / 2, NOW - HOUR))
    settings.history_path.chmod(0o640)
    with caplog.at_level(logging.ERROR):
        async with Client(make_recording_server()) as client:
            await eventually(lambda: any("readable by others" in r.getMessage()
                                         for r in caplog.records))  # fmt: skip
            message = await error(client, "history")
    assert code_of(message) == "CONFIG_INVALID"
    assert live.sockets == []
    assert len(lines_of(settings, "window_started")) == 1
    assert stat.S_IMODE(settings.history_path.stat().st_mode) == 0o640
    assert not any(str(settings.state_dir) in r.getMessage() for r in caplog.records)


async def test_pruning_removes_what_retention_no_longer_allows(
    live, settings, make_recording_server
):
    write(
        settings,
        started(NOW - timedelta(days=95)),
        ended(NOW - timedelta(days=92), NOW - timedelta(days=95)),
        started(NOW - timedelta(days=91)),
        change(NOW - timedelta(days=91), LAMP, "on"),
        change(NOW - timedelta(days=8), HEARTH, "occupied"),
        change(NOW - timedelta(days=2), LAMP, "off"),
        ended(NOW - timedelta(days=1), NOW - timedelta(days=91)),
        raw="not json\n",
    )
    async with Client(make_recording_server()):
        await eventually(lambda: lines_of(settings, "window_started")[-1]["t"] == t(NOW))
    kept = [line["change"] for line in lines_of(settings, "change") if line["found"] == "live"]
    assert kept == ["off"]
    starts = lines_of(settings, "window_started")
    # The older start is dropped; the one 91 days old is kept: its window reaches into the
    # last 90 days.
    assert [line["t"] for line in starts] == [t(NOW - timedelta(days=91)), t(NOW)]
    assert "not json" not in settings.history_path.read_text()
    assert stat.S_IMODE(settings.history_path.stat().st_mode) == 0o600


async def test_an_unwritable_history_ends_the_window_and_recording_resumes(
    live, settings, clock, sleep, make_recording_server
):
    # FakeSleep does not wait: without a hold the recorder retries at once, and after
    # hold_after waits it blocks until release(). Hold while the file is unwritable so
    # the history tool can be asked, then restore the file and let recording resume.
    sleep.hold_after = 4
    async with Client(make_recording_server()) as client:
        await eventually(lambda: lines_of(settings, "window_started"))
        clock.advance(minutes=1)
        settings.history_path.chmod(0o400)  # read only: appends fail
        live.current.push(_lamp_off())
        await eventually(lambda: len(sleep.delays) == 4)
        assert live.current.closed_by_server
        status = json.loads(settings.monitoring_status_path.read_text())
        assert status["state"] == "history_not_writable"
        result = await data(client, "history")
        assert result["monitoring"]["monitoring_now"] is False
        assert result["monitoring"]["state"] == "history_not_writable"
        sleep.release()
        settings.history_path.chmod(0o600)
        await eventually(lambda: len(lines_of(settings, "window_started")) == 2)
    first_end = lines_of(settings, "window_ended")[0]
    assert first_end["reason"] == "history_not_writable"
    assert first_end["t"] == "2026-03-10T21:20:00.000Z"  # the last moment written
    assert lines_of(settings, "change") == []  # the change was not kept: the gap shows it
    assert sleep.delays[:4] == [5.0, 30.0, 120.0, 300.0]


def _lamp_off() -> str:
    from .live import at_device

    return at_device(201, power="OFF")
