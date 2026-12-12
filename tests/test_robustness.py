"""What the recorder does when things go wrong: a full disk, a record lagging behind a
message, messages it cannot use, a failing login, a status that stops being updated, a
step of the wall clock, a recorder that dies, and a journal another process holds."""

import asyncio
import dataclasses
import errno
import fcntl
import json
import os

import pytest
from fastmcp import Client

from leviton_mcp import server as server_module
from leviton_mcp.history_files import RecorderLock
from leviton_mcp.leviton import live as live_module
from leviton_mcp.recorder import CRASHED_PROBLEM, LOCK_PROBLEM, NOT_WRITABLE_PROBLEM
from leviton_mcp.server import build_server, main, run_recorder

from .cloud import login_response
from .conftest import (
    FAST,
    LIVE_FAST,
    RECORD_FAST,
    data,
    eventually,
    history_lines,
    lines_of,
    no_op,
    write_probe_token,
)
from .live import KEEPALIVE, Script, at_device, notification


class FullDisk:
    """Makes every write to a file in the state directory fail, as a full disk or an
    exceeded quota does, while ``full`` is set."""

    def __init__(self, monkeypatch, settings, code: int) -> None:
        self.full = False
        self.code = code
        state = str(settings.state_dir)
        original = os.write

        def write(descriptor, data):
            if self.full:
                try:
                    target = os.readlink(f"/proc/self/fd/{descriptor}")
                except OSError:
                    target = ""
                if target.startswith(state):
                    raise OSError(code, os.strerror(code))
            return original(descriptor, data)

        monkeypatch.setattr(os, "write", write)


DISK_ERRORS = [errno.ENOSPC, errno.EDQUOT]


# --- 1. a history that cannot be written causes no connection ---------------------------


@pytest.mark.parametrize("code", DISK_ERRORS)
async def test_a_full_disk_at_start_opens_no_connection_and_backs_off(
    code, live, settings, sleep, make_recording_server, monkeypatch
):
    disk = FullDisk(monkeypatch, settings, code)
    disk.full = True
    sleep.hold_after = 4
    async with Client(make_recording_server()) as client:
        await eventually(lambda: len(sleep.delays) == 4)
        assert live.attempts == 0
        result = await data(client, "history")
        assert result["monitoring"]["problem"] == NOT_WRITABLE_PROBLEM
        sleep.release()
        disk.full = False
        await eventually(lambda: lines_of(settings, "window_started"))
    assert sleep.delays[:4] == [5.0, 30.0, 120.0, 300.0]
    assert live.attempts == 1


@pytest.mark.parametrize("code", DISK_ERRORS)
async def test_a_full_disk_mid_window_ends_it_and_waits_with_backoff(
    code, live, settings, clock, sleep, make_recording_server, monkeypatch
):
    disk = FullDisk(monkeypatch, settings, code)
    sleep.hold_after = 4
    async with Client(make_recording_server()):
        await eventually(lambda: lines_of(settings, "window_started"))
        clock.advance(minutes=1)
        disk.full = True
        live.current.push(at_device(201, power="OFF"))  # cannot be written
        await eventually(lambda: len(sleep.delays) == 4)
        assert len(live.sockets) == 1 and live.sockets[0].closed_by_server
        sleep.release()
        disk.full = False
        await eventually(lambda: len(lines_of(settings, "window_started")) == 2)
    assert sleep.delays[:4] == [5.0, 30.0, 120.0, 300.0]
    kinds = [(line["type"], line.get("reason")) for line in history_lines(settings)]
    assert kinds[:3] == [
        ("window_started", None),
        ("window_ended", "history_not_writable"),
        ("window_started", None),
    ]
    first_end = lines_of(settings, "window_ended")[0]
    assert first_end["t"] == "2026-03-10T21:20:00.000Z"  # the last moment written
    assert lines_of(settings, "change") == []  # the change was lost: the gap shows it


async def test_a_window_end_that_cannot_be_written_is_written_first_later(
    live, settings, clock, sleep, make_recording_server, monkeypatch
):
    disk = FullDisk(monkeypatch, settings, errno.ENOSPC)
    sleep.hold_after = 3
    async with Client(make_recording_server()):
        await eventually(lambda: lines_of(settings, "window_started"))
        clock.advance(minutes=1)
        live.current.push(KEEPALIVE)
        await eventually(lambda: json.loads(settings.monitoring_status_path.read_text())
                         ["confirmed_until"] == "2026-03-10T21:21:00.000Z")  # fmt: skip
        disk.full = True
        live.current.drop()  # the window's end cannot be written
        await eventually(lambda: len(sleep.delays) == 3)
        assert len(live.sockets) == 1
        sleep.release()
        disk.full = False
        await eventually(lambda: len(lines_of(settings, "window_started")) == 2)
    kinds = [line["type"] for line in history_lines(settings)]
    assert kinds[:3] == ["window_started", "window_ended", "window_started"]
    # Ended at the last moment the history took a write, not at the last message.
    assert lines_of(settings, "window_ended")[0]["t"] == "2026-03-10T21:20:00.000Z"
    assert sleep.delays[:3] == [5.0, 30.0, 120.0]


# --- 2. a read that lags behind a message -----------------------------------------------


@pytest.mark.parametrize(
    ("message", "change"),
    [({"brightness": 55}, "brightness"), ({"power": "OFF"}, "off")],
)
async def test_the_hourly_read_does_not_undo_a_recent_message(
    message, change, live, cloud, settings, make_recording_server
):
    timings = dataclasses.replace(RECORD_FAST, refresh=0.05)
    async with Client(make_recording_server(recorder_timings=timings)):
        await eventually(lambda: lines_of(settings, "window_started"))
        live.current.push(at_device(201, **message))  # the cloud's record still says 40, on
        await eventually(lambda: lines_of(settings, "change"))
        reads = len(cloud.reads())
        await eventually(lambda: len(cloud.reads()) >= reads + 4)  # a refresh or two
        live.current.push(at_device(201, **message))  # the device's own report, the same
        live.current.push(at_device(203, power="ON"))  # a fence
        await eventually(lambda: len(lines_of(settings, "change")) == 2)
    changes = [line["change"] for line in lines_of(settings, "change")]
    assert changes == [change, "on"]
    assert [line["reason"] for line in lines_of(settings, "window_ended")] == ["server_stopped"]


# --- 3. messages that cannot be used ----------------------------------------------------

MALFORMED = [
    notification(201, {"brightness": int("9" * 400)}),
    notification(201, {"brightness": -(10**300)}),
    notification(201, {"brightness": 1e308}),
    notification(201, {"brightness": "55"}),
    notification(201, {"brightness": [55]}),
    notification(201, {"brightness": {"value": 55}}),
    notification(201, {"brightness": None}),
    notification(201, {"power": ["ON"]}),
    notification(201, {"power": {"ON": True}}),
    notification(201, {"motionOccupied": 1}),
    notification(int("9" * 400), {"power": "OFF"}),
    notification(-201, {"power": "OFF"}),
    notification(201.0, {"power": "OFF"}),
    notification([201], {"power": "OFF"}),
    notification(201, None),
    notification(201, [1, 2]),
    json.dumps({"type": "notification"}),
    json.dumps({"type": "notification", "notification": "saved"}),
    json.dumps({"type": "notification", "notification": {"modelName": None}}),
    json.dumps({"type": ["status"], "status": "ready"}),
    json.dumps({"type": "status", "status": {"x": 1}}),
    json.dumps([1, 2]),
    "null",
    "3",
    '"text"',
    "{",
    "",
]


async def test_malformed_messages_are_skipped_and_the_window_goes_on(
    live, settings, sleep, make_recording_server
):
    async with Client(make_recording_server()) as client:
        await eventually(lambda: lines_of(settings, "window_started"))
        for message in MALFORMED:
            live.current.push(message)
        live.current.push(at_device(201, power="OFF"))
        await eventually(lambda: lines_of(settings, "change"))
        result = await data(client, "history")
    assert [line["change"] for line in lines_of(settings, "change")] == ["off"]
    assert result["monitoring"]["monitoring_now"] is True
    assert len(live.sockets) == 1 and sleep.delays == []


async def test_an_exception_while_handling_a_message_ends_the_window(
    live, settings, clock, sleep, make_recording_server, monkeypatch
):
    async with Client(make_recording_server()) as client:
        await eventually(lambda: lines_of(settings, "window_started"))
        clock.advance(minutes=1)
        live.current.push(KEEPALIVE)
        await eventually(lambda: json.loads(settings.monitoring_status_path.read_text())
                         ["confirmed_until"] == "2026-03-10T21:21:00.000Z")  # fmt: skip

        def broken(raw):
            raise RuntimeError("injected")

        monkeypatch.setattr(live_module, "_parse", broken)
        clock.advance(hours=3)
        live.current.push(KEEPALIVE)
        await eventually(lambda: lines_of(settings, "window_ended"))
        await eventually(lambda: sleep.delays)
        monkeypatch.undo()
        result = await data(client, "history")
    ended = lines_of(settings, "window_ended")[0]
    assert (ended["reason"], ended["t"]) == ("connection_lost", "2026-03-10T21:21:00.000Z")
    assert sleep.delays[0] == 5.0
    assert result["monitoring"]["gaps"]  # the three hours are not claimed


async def test_a_connection_task_that_stops_ends_the_feed(
    live, settings, clock, sleep, make_recorder_brand
):
    """A safeguard: the token check dies of an error nobody expected."""
    brand = make_recorder_brand(timings=dataclasses.replace(LIVE_FAST, token_check=0.02))

    async def broken():
        raise RuntimeError("injected")

    server = build_server(brand, settings, clock=clock, recording=True, sleep=sleep,
                          recorder_timings=RECORD_FAST, monotonic=clock.monotonic)  # fmt: skip
    async with Client(server):
        await eventually(lambda: lines_of(settings, "window_started"))
        brand._session.live_sign_in = broken
        await eventually(lambda: lines_of(settings, "window_ended"))
        await eventually(lambda: sleep.delays)
    assert lines_of(settings, "window_ended")[0]["reason"] == "connection_lost"
    assert sleep.delays[0] == 5.0


# --- 4. a failing login -----------------------------------------------------------------


async def test_a_failing_login_is_tried_at_most_every_15_minutes_while_unconnected(
    live, cloud, settings, sleep, make_recording_server
):
    settings.token_path.unlink()
    cloud.login_replies = [(503, {"error": {"statusCode": 503}})] * 10
    sleep.hold_after = 4
    async with Client(make_recording_server()):
        await eventually(lambda: len(sleep.delays) == 4)
    assert all(delay >= 900 for delay in sleep.delays)
    # Attempts at 0, 15, 30, 45 and 60 minutes: at most 5 in any 60 minutes, 4 an hour.
    assert len(cloud.logins()) == 4
    assert live.attempts == 0


async def test_a_failing_login_is_tried_at_most_four_times_an_hour_while_connected(
    live, cloud, settings, clock, make_recording_server
):
    # Due one minute after the test's start time.
    write_probe_token(settings, login_response(created="2026-01-09T22:21:00.000Z"))
    cloud.login_replies = [(503, {"error": {"statusCode": 503}})] * 100
    timings = dataclasses.replace(LIVE_FAST, token_check=0.005)
    async with Client(make_recording_server(timings=timings)):
        await eventually(lambda: lines_of(settings, "window_started"))
        for _ in range(60):  # an hour, a minute at a time
            clock.advance(minutes=1)
            live.current.push(KEEPALIVE)
            await asyncio.sleep(0.03)  # several token checks per minute
    assert 1 <= len(cloud.logins()) <= 4
    assert len(live.sockets) == 1  # the connection was kept


# --- 5. coverage only as far as proven --------------------------------------------------


CONFIRMED_NOTE = (
    "The connection is open and the server is monitoring now. The last message from the "
    "cloud arrived at 2026-03-10T15:21:00-06:00. A change after that would have arrived as "
    "a newer message, so the time since then is counted as monitored, not as a gap. If "
    "nothing arrives for 90 seconds, the connection is treated as lost and the window ends "
    "at its last message."
)


async def test_while_monitoring_the_time_since_the_last_message_is_confirmed_not_a_gap(
    live, settings, clock, make_recording_server
):
    async with Client(make_recording_server()) as client:
        await eventually(lambda: lines_of(settings, "window_started"))
        clock.advance(minutes=1)
        live.current.push(KEEPALIVE)
        await eventually(lambda: json.loads(settings.monitoring_status_path.read_text())
                         ["confirmed_until"] == "2026-03-10T21:21:00.000Z")  # fmt: skip
        clock.advance(seconds=20)
        result = await data(client, "history", since="2026-03-10T15:20")
    monitoring = result["monitoring"]
    assert monitoring["monitoring_now"] is True
    assert monitoring["monitored"] == "all"
    assert monitoring["gaps"] == []
    assert monitoring["confirmed_until"] == "2026-03-10T15:21:00-06:00"
    assert monitoring["confirmed_note"] == CONFIRMED_NOTE
    assert "gaps_note" not in result


async def test_another_process_monitoring_now_is_confirmed_the_same_way(
    live, settings, clock, make_recording_server, stdio_server
):
    async with Client(make_recording_server()):
        await eventually(lambda: lines_of(settings, "window_started"))
        clock.advance(minutes=1)
        live.current.push(KEEPALIVE)
        await eventually(lambda: json.loads(settings.monitoring_status_path.read_text())
                         ["confirmed_until"] == "2026-03-10T21:21:00.000Z")  # fmt: skip
        clock.advance(seconds=20)
        await eventually(lambda: json.loads(settings.monitoring_status_path.read_text())
                         ["updated"] == "2026-03-10T21:21:20.000Z")  # fmt: skip
        async with Client(stdio_server) as client:
            result = await data(client, "history", since="2026-03-10T15:20")
    monitoring = result["monitoring"]
    assert monitoring["recorder"] == "another_process"
    assert (monitoring["monitoring_now"], monitoring["monitored"]) == (True, "all")
    assert monitoring["confirmed_until"] == "2026-03-10T15:21:00-06:00"
    assert monitoring["gaps"] == [] and "gaps_note" not in result


async def test_a_recorder_whose_status_goes_stale_is_not_taken_to_be_monitoring(
    settings, cloud, clock, env
):
    from leviton_mcp.leviton import connect

    settings.state_dir.mkdir(parents=True, exist_ok=True)
    started = "2026-03-10T21:00:00.000Z"
    settings.history_path.write_text(json.dumps(
        {"t": started, "type": "window_started", "time_zone": "America/Denver", "baseline": []}
    ) + "\n")  # fmt: skip
    settings.history_path.chmod(0o600)
    settings.monitoring_status_path.write_text(json.dumps({
        "state": "monitoring", "window_started": started,
        "confirmed_until": "2026-03-10T21:10:00.000Z", "updated": "2026-03-10T21:10:00.000Z",
    }))  # fmt: skip
    settings.monitoring_status_path.chmod(0o600)
    held = RecorderLock(settings.recorder_lock_path)
    assert held.acquire()  # "another process" holds the lock, and has hung
    try:
        brand = connect(settings, transport=cloud.transport(), clock=clock, env=env,
                        op_reader=no_op, timings=FAST)  # fmt: skip
        async with Client(build_server(brand, settings, clock=clock)) as client:
            result = await data(client, "history", since="2026-03-10T15:00")
    finally:
        held.release()
    monitoring = result["monitoring"]
    assert monitoring["recorder"] == "another_process"
    assert monitoring["monitoring_now"] is False
    assert monitoring["monitored"] == "part"
    assert monitoring["gaps"] == [
        {"from": "2026-03-10T15:10:00-06:00", "to": "2026-03-10T15:20:00-06:00"}
    ]
    assert "confirmed_until" not in monitoring and "confirmed_note" not in monitoring
    assert "gaps_note" in result
    assert monitoring["status_note"] == (
        "The recording process has not updated its status since 2026-03-10T15:10:00-06:00; "
        "it may have stopped or hung. Monitoring is not assumed after the last time it "
        "confirmed."
    )


# --- 6. a step of the wall clock --------------------------------------------------------


async def test_a_wall_clock_step_back_does_not_stretch_the_waits(
    live, settings, clock, sleep, make_recording_server
):
    async with Client(make_recording_server()):
        await eventually(lambda: lines_of(settings, "window_started"))
        clock.now = clock.now.replace(hour=20)  # an hour back, with no time passing
        live.current.drop()
        await eventually(lambda: len(lines_of(settings, "window_started")) == 2)
    assert sleep.delays == [5.0]


# --- 7. a recorder that stops is reported -----------------------------------------------


async def test_a_recorder_that_dies_is_reported_by_history(
    live, settings, clock, sleep, make_recorder_brand
):
    live.scripts = [Script("refuse")]
    brand = make_recorder_brand()

    def broken():
        raise RuntimeError("injected")

    brand.sign_in_wait = broken  # a fault in the brand: the recorder cannot go on
    server = build_server(brand, settings, clock=clock, recording=True, sleep=sleep,
                          recorder_timings=RECORD_FAST, monotonic=clock.monotonic)  # fmt: skip
    async with Client(server) as client:
        await eventually(lambda: live.attempts)
        for _ in range(500):  # until the recorder has stopped
            result = await data(client, "history")
            if result["monitoring"]["recorder"] == "none":  # it stopped and let go of the lock
                break
            await asyncio.sleep(0.01)
    monitoring = result["monitoring"]
    assert monitoring["problem"] == CRASHED_PROBLEM
    assert monitoring["recorder"] == "none" and monitoring["monitoring_now"] is False


async def test_the_record_mode_reports_a_recorder_that_dies(
    live, settings, clock, sleep, make_recorder_brand
):
    live.scripts = [Script("refuse")]
    brand = make_recorder_brand()

    def broken():
        raise RuntimeError("injected")

    brand.sign_in_wait = broken
    healthy = await asyncio.wait_for(
        run_recorder(
            brand,
            settings,
            clock=clock,
            sleep=sleep,
            timings=RECORD_FAST,
            monotonic=clock.monotonic,
        ),  # fmt: skip
        5,
    )
    assert healthy is False


def test_main_exits_with_status_1_when_the_recorder_dies(monkeypatch, tmp_path):
    async def died(brand, settings, **kwargs):
        return False

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "c"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    monkeypatch.setattr(server_module, "run_recorder", died)
    with pytest.raises(SystemExit) as raised:
        main(["--transport", "record"])
    assert raised.value.code == 1


async def test_a_lock_that_cannot_be_taken_is_reported(live, settings, make_recording_server):
    settings.recorder_lock_path.mkdir(parents=True)  # cannot be opened as a file
    async with Client(make_recording_server()) as client:
        await asyncio.sleep(0.1)
        result = await data(client, "history")
    assert result["monitoring"]["problem"] == LOCK_PROBLEM
    assert str(settings.state_dir) not in json.dumps(result)
    assert live.attempts == 0


# --- 9. the journal never blocks the event loop -----------------------------------------


async def test_a_journal_held_by_another_process_does_not_block_the_event_loop(
    cloud, settings, clock, env
):
    from leviton_mcp.leviton import connect

    settings.state_dir.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(settings.command_journal_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(descriptor, fcntl.LOCK_EX)  # held for the whole command
    ticks = 0
    stop = asyncio.Event()

    async def ticker():
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.005)

    brand = connect(settings, transport=cloud.transport(), clock=clock, env=env,
                    op_reader=no_op, timings=FAST)  # fmt: skip
    try:
        async with Client(build_server(brand, settings, clock=clock)) as client:
            task = asyncio.create_task(ticker())
            result = await data(client, "turn_on", device="Den Hearth")
            stop.set()
            await task
    finally:
        os.close(descriptor)
    assert result["devices"][0]["outcome"] == "accepted"
    assert ticks >= 10  # the loop kept running while the journal waited for its lock


# --- the re-review's findings -----------------------------------------------------------


@pytest.fixture
def stdio_server(settings, cloud, clock, env):
    from leviton_mcp.leviton import connect

    brand = connect(settings, transport=cloud.transport(), clock=clock, env=env,
                    op_reader=no_op, timings=FAST)  # fmt: skip
    return build_server(brand, settings, clock=clock)


async def test_two_recorder_calls_at_once_sign_in_only_once(
    cloud, settings, clock, make_recorder_brand
):
    """The hourly read and the token check at the same moment, the token due and the
    login failing: the second must not sign in straight after the first failed."""
    from leviton_mcp.brand import FOR_RECORDER

    settings.token_path.unlink()
    cloud.login_replies = [(503, {"error": {"statusCode": 503}})] * 5
    brand = make_recorder_brand()

    async def as_recorder():
        FOR_RECORDER.set(True)
        return await asyncio.gather(brand.read_home(), brand.read_home(),
                                    return_exceptions=True)  # fmt: skip

    results = await asyncio.create_task(as_recorder())
    assert all(isinstance(r, Exception) for r in results)
    assert len(cloud.logins()) == 1
    # A tool call is not held back: it may sign in again.
    with pytest.raises(Exception):  # noqa: B017 (the 503 is the point, not its type)
        await brand.read_home()
    assert len(cloud.logins()) == 2
    await brand.close()


async def test_the_wait_after_a_failed_sign_in_ignores_wall_clock_steps(
    cloud, settings, clock, make_recorder_brand
):
    settings.token_path.unlink()
    cloud.login_replies = [(503, {"error": {"statusCode": 503}})]
    brand = make_recorder_brand()
    with pytest.raises(Exception):  # noqa: B017
        await brand.read_home()
    clock.now = clock.now.replace(hour=20)  # an hour back
    assert brand.sign_in_wait() == 900.0
    clock.advance(minutes=15)
    assert brand.sign_in_wait() == 0.0
    await brand.close()


async def test_a_change_cancelled_at_shutdown_is_not_claimed_by_the_window(
    live, settings, clock, make_recording_server, monkeypatch
):
    """The writer thread is busy with a status write when a change arrives, and the
    server stops before the change is written: the window must end before that change."""
    import threading

    from leviton_mcp import recorder as recorder_module

    entered, release = threading.Event(), threading.Event()
    original = recorder_module.write_status
    blocking = False

    def slow_status(path, status):
        if blocking:
            entered.set()
            release.wait(5)
        original(path, status)

    monkeypatch.setattr(recorder_module, "write_status", slow_status)
    async with Client(make_recording_server()):
        await eventually(lambda: lines_of(settings, "window_started"))
        clock.advance(minutes=1)
        blocking = True
        await eventually(entered.is_set)  # the writer thread is held
        live.current.push(at_device(201, power="OFF"))
        await asyncio.sleep(0.05)  # the change's write is queued behind it
        threading.Timer(0.3, release.set).start()
    assert lines_of(settings, "change") == []
    ended = lines_of(settings, "window_ended")[0]
    assert (ended["reason"], ended["t"]) == ("server_stopped", "2026-03-10T21:20:00.000Z")
