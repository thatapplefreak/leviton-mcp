"""Reconnects that cannot hammer the service: the backoff, the 5-second floor, bounded
waits, refused sign-ins, renewed tokens, cancellation and shutdown."""

import asyncio
import dataclasses
import json
import logging
import time

from fastmcp import Client

from leviton_mcp.history_files import RecorderLock

from .cloud import FRESH_TOKEN, REJECTED, login_response
from .conftest import LIVE_FAST, eventually, lines_of, write_probe_token
from .live import Script

BACKOFF = [5.0, 30.0, 120.0, 300.0, 900.0, 900.0]


async def test_failures_back_off_5_30_120_300_900_then_900(live, sleep, make_recording_server):
    live.scripts = [Script("refuse")] * 10
    sleep.hold_after = 6
    async with Client(make_recording_server()):
        await eventually(lambda: len(sleep.delays) == 6)
    assert sleep.delays == BACKOFF
    assert live.attempts == 6


async def test_the_backoff_starts_over_only_after_ten_minutes_ready(
    live, settings, clock, sleep, make_recording_server
):
    async with Client(make_recording_server()):
        for _ in range(2):  # dropped soon after ready: the steps climb
            await eventually(lambda: live.sockets and live.current.ready_seen)
            socket = live.current
            socket.drop()
            await eventually(lambda s=socket: live.current is not s)
        await eventually(lambda: live.current.ready_seen)
        await eventually(lambda: len(lines_of(settings, "window_started")) == 3)
        clock.advance(minutes=11)
        socket = live.current
        socket.drop()
        await eventually(lambda: len(sleep.delays) == 3)
    assert sleep.delays == [5.0, 30.0, 5.0]


async def test_a_refused_sign_in_backs_off_and_keeps_the_token(
    live, cloud, settings, sleep, make_recording_server
):
    live.scripts = [Script("unauthorized")]
    sleep.hold_after = 1
    async with Client(make_recording_server()):
        await eventually(lambda: sleep.delays)
    assert sleep.delays == [5.0]
    assert cloud.logins() == []
    assert settings.token_path.exists()
    assert live.sockets[0].closed_by_server
    assert lines_of(settings, "window_started") == []


async def test_a_sign_in_stopped_for_the_password_backs_off_without_requests(
    live, cloud, settings, sleep, make_recording_server
):
    settings.token_path.unlink()
    cloud.login_replies = [(401, REJECTED)]
    sleep.hold_after = 4
    async with Client(make_recording_server()):
        await eventually(lambda: len(sleep.delays) == 4)
        status = json.loads(settings.monitoring_status_path.read_text())
    assert [s.method for s in cloud.sent] == ["POST"]  # the one login, then nothing
    assert live.attempts == 0
    # After a failed sign-in the recorder waits at least 15 minutes before it could cause
    # another, whatever the backoff step.
    assert sleep.delays == [900.0] * 4
    assert status["state"] == "sign_in_stopped"
    assert "next_attempt" in status


async def test_a_connection_never_ready_hits_the_ready_limit(
    live, settings, sleep, make_recording_server
):
    live.scripts = [Script("never_ready")]
    sleep.hold_after = 1
    started = time.monotonic()
    async with Client(make_recording_server()):
        await eventually(lambda: sleep.delays)
    assert time.monotonic() - started < 2.5  # the ready limit is 0.5 s in tests
    assert live.sockets[0].closed_by_server
    assert len(live.sockets[0].received) == 1  # the sign-in only: no subscription


async def test_a_slow_ready_hits_the_ready_limit(live, sleep, make_recording_server):
    live.scripts = [Script("late", late_by=2.0)]
    sleep.hold_after = 1
    async with Client(make_recording_server()):
        await eventually(lambda: sleep.delays)
    assert live.sockets[0].closed_by_server and live.sockets[0].subscribed == []


async def test_a_socket_that_never_opens_hits_the_open_limit(live, sleep, make_recording_server):
    live.scripts = [Script("hang")]
    sleep.hold_after = 1
    async with Client(make_recording_server()):
        await eventually(lambda: sleep.delays, limit=3)
    assert sleep.delays == [5.0]


async def test_a_renewed_token_reconnects_at_once_at_most_once_in_ten_minutes(
    live, cloud, settings, clock, sleep, make_recording_server, caplog
):
    timings = dataclasses.replace(LIVE_FAST, token_check=0.02)
    # The cached token is due 60 days less an hour after 2026-03-09T15:00Z, so on
    # 2026-05-08 at 14:00. The fresh one is due 5 minutes after the clock is moved there.
    fresh = login_response(FRESH_TOKEN, created="2026-03-09T16:05:00.000Z")
    cloud.login_replies = [
        (200, fresh),
        (200, login_response("tok-" + "0a1b2c3d" * 7, created="2026-05-08T15:06:00.000Z")),
    ]
    caplog.set_level(logging.INFO, logger="leviton_mcp.recorder")
    async with Client(make_recording_server(timings=timings)):
        await eventually(lambda: lines_of(settings, "window_started"))
        clock.now = clock.now.replace(month=5, day=8, hour=15, minute=0)  # past the cached token
        await eventually(lambda: len(lines_of(settings, "window_started")) == 2)
        # Planned: no backoff. The wall clock jumped, but no time passed on the monotonic
        # clock since the last attempt, so the 5-second floor holds it back.
        assert sleep.delays == [5.0]
        assert live.sockets[1].received[0] == {"token": fresh}
        clock.advance(minutes=6)  # past the fresh token: a second renewal within 10 minutes
        await eventually(lambda: len(sleep.delays) == 2)
    assert [line["reason"] for line in lines_of(settings, "window_ended")][:2] == [
        "token_renewed",
        "token_renewed",
    ]
    lines = [r.getMessage() for r in caplog.records if r.name == "leviton_mcp.recorder"]
    assert lines.count("Monitoring window ended (token_renewed); reconnecting now") == 1
    # The second one backs off.
    assert "Monitoring window ended (token_renewed); reconnecting in 5 s" in lines
    assert len(cloud.logins()) == 2


async def test_two_attempts_are_never_within_five_seconds(
    live, cloud, settings, clock, sleep, make_recording_server
):
    """A planned reconnect 3 s after the last attempt waits the other 2 s."""
    # Due 2 s after the test's start time (60 days less an hour after it was issued).
    write_probe_token(settings, login_response(created="2026-01-09T22:20:02.000Z"))
    cloud.login_replies = [(200, login_response(FRESH_TOKEN, created="2026-03-10T21:20:00.000Z"))]
    timings = dataclasses.replace(LIVE_FAST, token_check=0.02)
    async with Client(make_recording_server(timings=timings)):
        await eventually(lambda: lines_of(settings, "window_started"))
        clock.advance(seconds=3)
        await eventually(lambda: len(lines_of(settings, "window_started")) == 2)
    assert sleep.delays == [2.0]
    assert lines_of(settings, "window_ended")[0]["reason"] == "token_renewed"


async def test_stopping_mid_connect_closes_and_releases_everything(
    live, settings, make_recording_server
):
    live.scripts = [Script("never_ready")]
    server = make_recording_server(
        timings=dataclasses.replace(LIVE_FAST, ready=30.0), recorder_timings=None
    )
    started = time.monotonic()
    async with Client(server):
        await eventually(lambda: live.sockets)
    assert time.monotonic() - started < 3
    assert live.sockets[0].closed_by_server
    assert lines_of(settings, "window_started") == []
    lock = RecorderLock(settings.recorder_lock_path)
    assert lock.acquire()
    lock.release()
    assert json.loads(settings.monitoring_status_path.read_text())["state"] == "stopped"


async def test_stopping_is_bounded_even_when_the_close_handshake_hangs(
    live, settings, make_recording_server
):
    live.scripts = [Script(hang_close=True)]
    started = time.monotonic()
    async with Client(make_recording_server()):
        await eventually(lambda: lines_of(settings, "window_started"))
    assert time.monotonic() - started < 3  # the close limit is 0.5 s in tests
    assert lines_of(settings, "window_ended")[0]["reason"] == "server_stopped"
    assert asyncio  # used by the fakes
