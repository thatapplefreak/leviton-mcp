"""Which process records: the HTTP service or the record mode, one at a time by the lock;
stdio never. What a process that is not recording says, and crash recovery."""

import asyncio
import json
import os
import signal
import socket

import pytest
from fastmcp import Client

from leviton_mcp import server as server_module
from leviton_mcp.history_files import RecorderLock
from leviton_mcp.server import main, run_recorder

from .conftest import FAST, RECORD_FAST, data, eventually, lines_of, no_op
from .test_surface import run_every_tool


@pytest.fixture
def stdio_server(settings, cloud, clock, env):
    """A server built as stdio builds it: recording off. Its opener fails the test."""
    from leviton_mcp.leviton import connect
    from leviton_mcp.server import build_server

    async def opener(url):
        raise AssertionError("a stdio server opened a live connection")

    brand = connect(settings, transport=cloud.transport(), clock=clock, env=env,
                    op_reader=no_op, timings=FAST, opener=opener)  # fmt: skip
    return build_server(brand, settings, clock=clock)


async def test_a_stdio_server_never_opens_a_live_connection(cloud, settings, stdio_server):
    week = {"totals": []}
    cloud.energy = {view: (200, week) for view in ("Day", "Week", "Month", "Year")}
    async with Client(stdio_server) as client:
        await run_every_tool(client)
        await data(client, "history")
    assert not settings.history_path.exists()
    assert not settings.recorder_lock_path.exists()
    assert not settings.monitoring_status_path.exists()


def test_main_records_in_http_mode_only(monkeypatch, tmp_path):
    from leviton_mcp import http

    built = []

    class Built:
        def run(self, **kwargs):
            pass

    def fake_build(*args, **kwargs):
        built.append(kwargs.get("recording", False))
        return Built()

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "c"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    monkeypatch.setattr(server_module, "build_server", fake_build)
    monkeypatch.setattr(http, "load_auth", lambda settings: object())
    monkeypatch.setattr(http, "run_http", lambda *a, **k: None)
    main(["--transport", "stdio"])
    main(["--transport", "http"])
    assert built == [False, True]


def test_main_runs_the_recorder_in_record_mode_without_building_a_server(monkeypatch, tmp_path):
    ran = []

    async def fake_run(brand, settings, **kwargs):
        ran.append(settings.state_dir)
        return True

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "c"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    monkeypatch.setattr(server_module, "run_recorder", fake_run)
    monkeypatch.setattr(server_module, "build_server", lambda *a, **k: pytest.fail("no server"))
    main(["--transport", "record"])
    assert ran == [tmp_path / "s" / "leviton-mcp"]


def test_record_mode_exits_with_status_2_on_a_bad_setting(monkeypatch, tmp_path):
    monkeypatch.setenv("LEVITON_MCP_PORT", "not-a-number")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "c"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "s"))
    monkeypatch.setattr(server_module, "run_recorder", lambda *a, **k: pytest.fail("ran"))
    with pytest.raises(SystemExit) as raised:
        main(["--transport", "record"])
    assert raised.value.code == 2


async def test_two_recording_servers_one_records_the_other_takes_over(
    live, settings, make_recording_server
):
    first = Client(make_recording_server())
    await first.__aenter__()
    try:
        await eventually(lambda: lines_of(settings, "window_started"))
        async with Client(make_recording_server()) as other:
            await asyncio.sleep(0.2)  # several lock retries
            assert len(live.sockets) == 1
            result = await data(other, "history")
            assert result["monitoring"]["recorder"] == "another_process"
            assert result["monitoring"]["monitoring_now"] is True
            await first.__aexit__(None, None, None)
            first = None
            # The first stopped: the second takes the lock within a retry and connects.
            await eventually(lambda: len(lines_of(settings, "window_started")) == 2)
            result = await data(other, "history")
    finally:
        if first is not None:
            await first.__aexit__(None, None, None)
    assert result["monitoring"]["recorder"] == "this_process"
    assert len(live.sockets) == 2


async def test_two_clients_of_one_server_share_one_recorder(live, settings, make_recording_server):
    server = make_recording_server()
    async with Client(server) as one, Client(server) as two:
        await eventually(lambda: lines_of(settings, "window_started"))
        await data(one, "history")
        await data(two, "history")
        await asyncio.sleep(0.1)
    assert len(live.sockets) == 1


async def test_a_stdio_history_reads_the_recorders_files(
    live, settings, clock, make_recording_server, stdio_server
):
    async with Client(make_recording_server()):
        await eventually(lambda: lines_of(settings, "window_started"))
        clock.advance(minutes=10)
        # The recorder rewrites its status now and then; another process trusts it only
        # while it is fresh.
        await eventually(lambda: json.loads(settings.monitoring_status_path.read_text())
                         ["updated"] == "2026-03-10T21:30:00.000Z")  # fmt: skip
        await eventually(lambda: json.loads(settings.monitoring_status_path.read_text())
                         ["state"] == "monitoring")  # fmt: skip
        async with Client(stdio_server) as client:
            result = await data(client, "history")
    monitoring = result["monitoring"]
    assert monitoring["recorder"] == "another_process"
    assert monitoring["monitoring_now"] is True
    assert monitoring["monitored"] == "part"  # the window started at the test's start time
    assert "never_note" not in result


async def test_with_no_recorder_an_open_window_ended_at_the_last_confirmed_time(
    settings, clock, stdio_server
):
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    started = "2026-03-10T20:00:00.000Z"
    history = [
        {"t": started, "type": "window_started", "time_zone": "America/Denver", "baseline": []},
    ]
    settings.history_path.write_text("".join(json.dumps(line) + "\n" for line in history))
    settings.history_path.chmod(0o600)
    settings.monitoring_status_path.write_text(json.dumps({
        "state": "monitoring", "window_started": started,
        "confirmed_until": "2026-03-10T20:40:00.000Z", "updated": "2026-03-10T20:40:00.000Z",
    }))  # fmt: skip
    settings.monitoring_status_path.chmod(0o600)
    before = settings.history_path.read_text()
    async with Client(stdio_server) as client:
        result = await data(client, "history")
    monitoring = result["monitoring"]
    assert monitoring["recorder"] == "none"
    assert monitoring["monitoring_now"] is False
    assert monitoring["state"] == "stopped"
    assert monitoring["windows"] == [
        {
            "start": "2026-03-10T14:00:00-06:00",
            "end": "2026-03-10T14:40:00-06:00",
            "end_reason": "stopped_unexpectedly",
        }
    ]
    assert settings.history_path.read_text() == before  # read only
    assert clock.now


@pytest.mark.parametrize(
    ("status_names_it", "change_at", "ended_at"),
    [
        (True, "2026-03-10T20:10:00.000Z", "2026-03-10T20:40:00.000Z"),
        (False, "2026-03-10T20:10:00.000Z", "2026-03-10T20:10:00.000Z"),
        (False, None, "2026-03-10T20:00:00.000Z"),
    ],
)
async def test_a_crash_is_closed_as_a_gap_at_the_next_start(
    live, settings, make_recording_server, status_names_it, change_at, ended_at
):
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    started = "2026-03-10T20:00:00.000Z"
    history = [
        {"t": started, "type": "window_started", "time_zone": "America/Denver",
         "baseline": [{"key": "201", "name": "Study Lamp", "room": "Study", "kind": "light",
                       "control": "dimmer", "record": {"on": True, "brightness": 40}}]},
    ]  # fmt: skip
    if change_at:
        history.append({"t": change_at, "type": "change",
                        "device": {"key": "203", "name": "Den Hearth", "room": "Den",
                                   "kind": "light"},
                        "change": "off", "previous": {"on": True}, "source": "elsewhere",
                        "via": "no_cloud_client", "found": "live"})  # fmt: skip
    settings.history_path.write_text("".join(json.dumps(line) + "\n" for line in history))
    settings.history_path.chmod(0o600)
    status = {"state": "monitoring", "window_started": started if status_names_it else None,
              "confirmed_until": "2026-03-10T20:40:00.000Z"}  # fmt: skip
    settings.monitoring_status_path.write_text(json.dumps(status))
    settings.monitoring_status_path.chmod(0o600)
    async with Client(make_recording_server()):
        await eventually(lambda: lines_of(settings, "window_started")[1:])
    first_end = lines_of(settings, "window_ended")[0]
    assert first_end == {"t": ended_at, "type": "window_ended", "started": started,
                         "reason": "stopped_unexpectedly"}  # fmt: skip


# --- the record mode --------------------------------------------------------------------


@pytest.fixture
def listeners(monkeypatch):
    """Every attempt to listen: the record mode must open none."""
    attempts = []
    for name in ("bind", "listen"):
        original = getattr(socket.socket, name)

        def refuse(self, *args, _name=name, _original=original, **kwargs):
            attempts.append(_name)
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(socket.socket, name, refuse)
    loop_class = asyncio.base_events.BaseEventLoop
    original_server = loop_class.create_server

    async def create_server(self, *args, **kwargs):
        attempts.append("create_server")
        return await original_server(self, *args, **kwargs)

    monkeypatch.setattr(loop_class, "create_server", create_server)
    return attempts


async def test_the_record_mode_records_and_stops_cleanly_on_sigterm(
    live, settings, clock, sleep, make_recorder_brand, listeners
):
    task = asyncio.create_task(
        run_recorder(
            make_recorder_brand(),
            settings,
            clock=clock,
            sleep=sleep,
            timings=RECORD_FAST,
            monotonic=clock.monotonic,
        )  # fmt: skip
    )
    await eventually(lambda: lines_of(settings, "window_started"))
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(task, 5)
    assert live.current.closed_by_server
    assert lines_of(settings, "window_ended")[0]["reason"] == "server_stopped"
    assert json.loads(settings.monitoring_status_path.read_text())["state"] == "stopped"
    lock = RecorderLock(settings.recorder_lock_path)
    assert lock.acquire()
    lock.release()
    assert listeners == []
    # The handlers are removed again: SIGINT is Python's own once more.
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


async def test_the_record_mode_stops_on_sigint_too(
    live, settings, clock, sleep, make_recorder_brand
):
    task = asyncio.create_task(
        run_recorder(
            make_recorder_brand(),
            settings,
            clock=clock,
            sleep=sleep,
            timings=RECORD_FAST,
            monotonic=clock.monotonic,
        )  # fmt: skip
    )
    await eventually(lambda: lines_of(settings, "window_started"))
    os.kill(os.getpid(), signal.SIGINT)
    await asyncio.wait_for(task, 5)
    assert lines_of(settings, "window_ended")[0]["reason"] == "server_stopped"


async def test_the_lock_works_from_the_record_mode_to_the_http_service_and_back(
    live, settings, clock, sleep, make_recorder_brand, make_recording_server
):
    recorder = asyncio.create_task(
        run_recorder(
            make_recorder_brand(),
            settings,
            clock=clock,
            sleep=sleep,
            timings=RECORD_FAST,
            monotonic=clock.monotonic,
        )  # fmt: skip
    )
    await eventually(lambda: lines_of(settings, "window_started"))
    async with Client(make_recording_server()) as client:
        await asyncio.sleep(0.2)
        result = await data(client, "history")
        assert result["monitoring"]["recorder"] == "another_process"
        assert len(live.sockets) == 1
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(recorder, 5)
        await eventually(lambda: len(lines_of(settings, "window_started")) == 2)
        # Now the HTTP service records; a record mode started now waits.
        second = asyncio.create_task(
            run_recorder(
                make_recorder_brand(),
                settings,
                clock=clock,
                sleep=sleep,
                timings=RECORD_FAST,
                monotonic=clock.monotonic,
            )  # fmt: skip
        )
        await asyncio.sleep(0.2)
        assert len(live.sockets) == 2
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait_for(second, 5)
        result = await data(client, "history")
    assert result["monitoring"]["recorder"] == "this_process"
