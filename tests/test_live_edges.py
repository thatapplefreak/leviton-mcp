"""Frames the connection cannot take, a late but timely "ready", the status file, the
hourly prune, and the HTTP app's own lifespan."""

import dataclasses
import json
from datetime import timedelta

from fastmcp import Client

from leviton_mcp import http
from leviton_mcp.config import Settings
from leviton_mcp.server import build_server

from .cloud import LANDING_LIGHT_ID, add_landing_light
from .conftest import RECORD_FAST, eventually, lines_of
from .live import KEEPALIVE, Script, at_device
from .test_http import BASE_URL, FAKE_CLIENT_SECRET, serving


async def test_a_binary_frame_ends_the_connection(live, settings, make_recording_server):
    async with Client(make_recording_server()):
        await eventually(lambda: lines_of(settings, "window_started"))
        live.current.push(b"\x00\x01")
        await eventually(lambda: lines_of(settings, "window_ended"))
    assert lines_of(settings, "window_ended")[0]["reason"] == "connection_lost"


async def test_a_frame_over_one_mebibyte_ends_the_connection(live, settings, make_recording_server):
    async with Client(make_recording_server()):
        await eventually(lambda: lines_of(settings, "window_started"))
        live.current.push(json.dumps({"type": "keepalive", "pad": "x" * (1 << 20)}))
        await eventually(lambda: lines_of(settings, "window_ended"))
    assert lines_of(settings, "window_ended")[0]["reason"] == "connection_lost"


async def test_a_ready_that_is_late_but_within_the_limit_is_fine(
    live, settings, sleep, make_recording_server
):
    live.scripts = [Script("late", late_by=0.1)]
    async with Client(make_recording_server()):
        await eventually(lambda: lines_of(settings, "window_started"))
    assert sleep.delays == []


async def test_the_status_file_says_what_the_recorder_is_doing(
    live, settings, clock, sleep, make_recording_server
):
    path = settings.monitoring_status_path
    sleep.hold_after = 1
    async with Client(make_recording_server()):
        await eventually(lambda: lines_of(settings, "window_started"))
        clock.advance(seconds=20)
        live.current.push(KEEPALIVE)
        await eventually(lambda: json.loads(path.read_text())["confirmed_until"]
                         == "2026-03-10T21:20:20.000Z")  # fmt: skip
        monitoring = json.loads(path.read_text())
        live.current.drop()
        await eventually(lambda: json.loads(path.read_text())["state"]
                         == "waiting_to_reconnect")  # fmt: skip
        waiting = json.loads(path.read_text())
    assert monitoring["state"] == "monitoring"
    assert monitoring["window_started"] == "2026-03-10T21:20:00.000Z"
    assert waiting["next_attempt"] == "2026-03-10T21:20:25.000Z"  # 5 s after the drop
    assert json.loads(path.read_text())["state"] == "stopped"


async def test_old_occupancy_changes_are_pruned_every_hour_while_recording(
    live, cloud, settings, clock, make_recording_server
):
    add_landing_light(cloud)
    timings = dataclasses.replace(RECORD_FAST, prune=0.05)
    async with Client(make_recording_server(recorder_timings=timings)):
        await eventually(lambda: lines_of(settings, "window_started"))
        live.current.push(at_device(LANDING_LIGHT_ID, power="ON", occupied=True))
        await eventually(lambda: len(lines_of(settings, "change")) == 2)
        clock.advance(days=7, hours=1)
        await eventually(lambda: len(lines_of(settings, "change")) == 1)
    assert lines_of(settings, "change")[0]["change"] == "on"
    assert timedelta  # (imported for readers comparing with the spec's 7 days)


async def test_the_http_apps_lifespan_runs_one_recorder(
    live, cloud, settings, clock, sleep, make_recorder_brand
):
    from leviton_mcp.http import OAuthSecrets

    http_settings = Settings(
        config_dir=settings.config_dir,
        state_dir=settings.state_dir,
        base_url=BASE_URL,
        github_login="octo-owner",
        github_user_id=4242,
    )
    auth = http.build_auth(http_settings, OAuthSecrets("Ov23liFAKE", FAKE_CLIENT_SECRET), "k" * 64)
    server = build_server(
        make_recorder_brand(), http_settings, auth, clock=clock, recording=True, sleep=sleep,
        recorder_timings=RECORD_FAST, monotonic=clock.monotonic,
    )  # fmt: skip
    app = http.http_app(server, http_settings)
    async with serving(app) as web:
        await eventually(lambda: lines_of(settings, "window_started"))
        for _ in range(2):  # two clients; neither is signed in
            reply = await web.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            assert reply.status_code == 401
    assert len(live.sockets) == 1
    assert lines_of(settings, "window_ended")[0]["reason"] == "server_stopped"
