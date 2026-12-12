"""A full recording run: connect, subscribe, changes from every source, an hourly read with
a new device, a renewed token, a drop and a reconnect, and shutdown. The fake live
connection and the fake cloud fail the test on any unconfirmed frame or request (at
teardown), and nothing sensitive may reach the log, even at DEBUG."""

import dataclasses
import json
import logging
import re

from fastmcp import Client

from leviton_mcp.redact import install_log_scrubbing

from .cloud import (
    EMAIL,
    FRESH_TOKEN,
    LANDING_LIGHT_ID,
    PASSWORD,
    TOKEN,
    USER_ID,
    add_landing_light,
    is_confirmed,
    login_response,
    switch,
)
from .conftest import LIVE_FAST, RECORD_FAST, data, eventually, lines_of
from .live import CONNECTION_ID, KEEPALIVE, MARKER, at_device, through_cloud

NAMES = ("Study Lamp", "Den Fan", "Den Hearth", "Porch Light", "Landing Light", "Loft Lamp", "Den",
         "Study", "Sunroom", "Landing")  # fmt: skip


async def test_a_full_run_sends_only_confirmed_frames_and_logs_nothing_sensitive(
    live, cloud, settings, clock, make_recording_server, caplog
):
    install_log_scrubbing()
    add_landing_light(cloud)
    fresh = login_response(FRESH_TOKEN, created="2026-03-09T16:05:00.000Z")
    cloud.login_replies = [(200, fresh)]
    server = make_recording_server(
        timings=dataclasses.replace(LIVE_FAST, token_check=0.02),
        recorder_timings=dataclasses.replace(RECORD_FAST, refresh=0.1),
    )
    with caplog.at_level(logging.DEBUG):
        async with Client(server) as client:
            await eventually(lambda: lines_of(settings, "window_started"))
            await data(client, "turn_off", device="Study Lamp")
            live.current.push(at_device(LANDING_LIGHT_ID, power="ON", occupied=True))
            live.current.push(through_cloud(202, brightness=100))
            live.current.push(KEEPALIVE)
            cloud.switches.append(switch(206, "Loft Lamp", "D26HD", "table-lamp", 11))
            await eventually(lambda: 206 in live.current.subscribed)
            live.current.drop(1011)
            await eventually(lambda: len(live.sockets) == 2 and live.current.subscribed)
            clock.now = clock.now.replace(month=5, day=8, hour=15, minute=0)  # token due
            await eventually(lambda: len(lines_of(settings, "window_started")) == 3)
            await data(client, "history")
            await data(client, "occupancy")
    assert [line["reason"] for line in lines_of(settings, "window_ended")] == [
        "connection_lost", "token_renewed", "server_stopped",
    ]  # fmt: skip
    for socket in live.sockets:
        assert socket.closed_by_server
        assert socket.received[0]["token"] in (login_response(), fresh)
    for sent in cloud.sent:
        assert is_confirmed(sent.method, sent.path), (sent.method, sent.path)
    assert [b for _, b in cloud.patches()] == [{"power": "OFF"}]
    # This server's own records. (The HTTP library's are held at WARNING by main(): it
    # logs full URLs; the token is scrubbed from them in any case.)
    ours = [r for r in caplog.records if r.name.startswith(("leviton_mcp", "websockets"))]
    rendered = "\n".join(f"{r.getMessage()}\n{r.exc_text or ''}" for r in ours)
    everything = "\n".join(r.getMessage() for r in caplog.records)
    for secret in (TOKEN, FRESH_TOKEN, EMAIL, PASSWORD, MARKER):
        assert secret not in everything, secret
    assert "Live connection ready; 5 devices subscribed (0 not monitored)" in rendered
    assert "Monitoring window started" in rendered
    assert "Monitoring window ended (connection_lost); reconnecting in 5 s" in rendered
    assert "closed (code 1011)" in rendered
    for secret in (TOKEN, FRESH_TOKEN, EMAIL, PASSWORD, USER_ID, MARKER, CONNECTION_ID,
                   "motionOccupied", "IotSwitch", "modelId", '"token"', "canned close",
                   str(settings.state_dir)):  # fmt: skip
        assert secret not in rendered, secret
    for name in NAMES:
        assert not re.search(rf"\b{re.escape(name)}\b", rendered), name
    for key in ("201", "202", "203", "204", "205", "206"):
        assert not re.search(rf"\b{key}\b", rendered), key
    # The history holds names, as it must, but never the marker or a raw message.
    text = settings.history_path.read_text()
    assert MARKER not in text and "rssi" not in text and "client_id" not in text
    # Every line is a JSON object, apart from the empty lines that prove it writable.
    assert all(json.loads(line) for line in text.splitlines() if line)


async def test_no_result_of_the_new_tools_holds_a_key(live, cloud, settings, make_recording_server):
    add_landing_light(cloud)
    async with Client(make_recording_server()) as client:
        await eventually(lambda: lines_of(settings, "window_started"))
        live.current.push(at_device(LANDING_LIGHT_ID, power="ON", occupied=True))
        await eventually(lambda: lines_of(settings, "change"))
        results = [await data(client, "history"), await data(client, "occupancy")]
    text = json.dumps(results)
    assert '"key"' not in text and str(LANDING_LIGHT_ID) not in text
    for leaked in (TOKEN, MARKER, "client_id", "IotSwitch", "rssi", "chgReason"):
        assert leaked not in text
