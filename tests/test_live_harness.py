"""The research harness that drives the server against two real devices
(`research/tools/server_live.py`), run here only against the fake cloud: it refuses to
start unless it can restore, it always restores both devices, and its guards hold."""

import asyncio
import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import pytest

from .cloud import HANG, TOKEN, login_response, switch
from .conftest import FAST

_spec = importlib.util.spec_from_file_location(
    "server_live", Path(__file__).parents[1] / "research" / "tools" / "server_live.py"
)
assert _spec is not None and _spec.loader is not None
live = importlib.util.module_from_spec(_spec)
sys.modules["server_live"] = live  # its dataclasses look their module up there
_spec.loader.exec_module(live)

LAMP, FAN = 201, 202  # Study Lamp (Study, on at 40), Den Fan (Den, on at 50)
ORIGINAL = {"light": {"power": "ON", "brightness": 40}, "fan": {"power": "ON", "brightness": 50}}


class FakeTime:
    """The harness's clock and sleep: waiting moves the clock, nothing really waits."""

    def __init__(self) -> None:
        self.now = 0.0

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def reads(cloud):
    cloud.switch_reads = True  # the harness reads each device directly
    cloud.repeats_allowed = True  # its restore may resend a saved value


@pytest.fixture
def token_file(tmp_path) -> Path:
    path = tmp_path / "token.json"
    created = datetime.now(UTC).isoformat()  # the harness runs on the real clock
    path.write_text(json.dumps(login_response(created=created)))
    return path


@pytest.fixture
def harness(cloud, tmp_path, token_file):
    """Run the harness; returns (exit status, printed lines)."""

    async def run(calls, *extra, out=None, light="Study Lamp", timings=FAST):
        lines: list[str] = []
        argv = ["--out", str(out or tmp_path / "run"), "--room", "Study", "--light", light,
                "--fan", "Den Fan", "--fan-room", "Den", *extra, json.dumps(calls)]  # fmt: skip
        fake = FakeTime()
        status = await live.run(
            live.parse(argv),
            inner=cloud.transport(),
            token_file=token_file,
            timings=timings,
            sleep=fake.sleep,
            clock=fake.clock,
            echo=lines.append,
        )
        return status, lines

    return run


def state(cloud, switch_id: int) -> dict:
    record = cloud.switch(switch_id)
    return {"power": record["power"], "brightness": record["brightness"]}


def restored_lines(lines):
    return lines[-2:]


ALL_RESTORED = ["RESTORED light: Study Lamp", "RESTORED fan: Den Fan"]


async def test_a_run_restores_both_devices_and_says_so_last(cloud, harness, tmp_path):
    status, lines = await harness(
        [
            ["list_devices", {}],
            ["turn_off", {"device": "Study Lamp"}],
            ["set_speed", {"device": "Den Fan", "speed": "high"}],
        ]  # fmt: skip
    )
    assert status == 0
    assert restored_lines(lines) == ALL_RESTORED
    assert {"light": state(cloud, LAMP), "fan": state(cloud, FAN)} == ORIGINAL
    assert json.loads((tmp_path / "run" / "original.json").read_text()) == ORIGINAL
    assert cloud.patches() == [
        (LAMP, {"power": "OFF"}),  # the calls
        (FAN, {"brightness": 75}),
        (LAMP, {"power": "ON"}),  # the restore
        (FAN, {"brightness": 50}),
    ]
    log = (tmp_path / "run" / "run.jsonl").read_text()
    assert TOKEN not in log and TOKEN not in "\n".join(lines)


async def test_a_device_that_was_off_ends_off_at_its_brightness(cloud, harness):
    cloud.switch(LAMP)["power"] = "OFF"
    status, lines = await harness([["set_brightness", {"device": "Study Lamp", "brightness": 70}]])
    assert status == 0 and restored_lines(lines) == ALL_RESTORED
    assert cloud.patches() == [
        (LAMP, {"brightness": 70}),
        (LAMP, {"brightness": 40}),  # brightness first: the cloud records it on at 40
        (LAMP, {"power": "OFF"}),  # then power, so it ends off
    ]
    assert state(cloud, LAMP) == {"power": "OFF", "brightness": 40}


async def test_it_refuses_to_start_in_a_folder_that_exists(cloud, harness, tmp_path):
    (tmp_path / "old").mkdir()
    status, lines = await harness([["turn_off", {"device": "Study Lamp"}]], out=tmp_path / "old")
    assert status == 1 and lines[-1].startswith("NOT STARTED")
    assert cloud.sent == []


@pytest.mark.parametrize(
    ("change", "light"),
    [
        (None, "study lamp"),  # the name must match exactly
        (None, "Den Fan"),  # not in that room
        (lambda cloud: cloud.switches.append(
            switch(299, "Study Lamp", "D26HD", "bulb", 11, power="ON", brightness=60)),
         "Study Lamp"),  # two devices with the name in the room
        (lambda cloud: cloud.switch(FAN).update(residentialRoomId=11), "Den Fan"),  # a fan
    ],
)  # fmt: skip
async def test_it_refuses_to_start_unless_each_name_is_one_device_in_its_room(
    cloud, harness, change, light
):
    if change:
        change(cloud)
    status, lines = await harness([["list_devices", {}]], light=light)
    assert status == 1 and lines[-1].startswith("NOT STARTED")
    assert cloud.patches() == []


@pytest.mark.parametrize(
    "call",
    [
        ["turn_off", {"device": "Corner Globe"}],
        ["turn_off", {"kind": "light"}],
        ["turn_off", {"device": "Study Lamp", "kind": "light"}],
        ["turn_off", {"device": "Study Lamp", "room": "Den"}],
        ["set_device_kind", {"device": "Study Lamp", "kind": "fan"}],
        ["mystery", {}],
    ],
)
async def test_it_refuses_calls_for_anything_but_the_two_devices(cloud, harness, call):
    status, lines = await harness([["list_devices", {}], call])
    assert status == 1 and lines[-1].startswith("NOT STARTED")
    assert cloud.sent == []


@pytest.mark.parametrize("brightness", [0, None, 40.5])
async def test_it_refuses_to_start_if_a_state_cannot_be_saved(cloud, harness, brightness):
    cloud.switch(FAN)["brightness"] = brightness
    status, lines = await harness([["turn_off", {"device": "Study Lamp"}]])
    assert status == 1 and "cannot be saved" in lines[-1]
    assert cloud.patches() == []


async def test_it_refuses_to_start_if_a_device_cannot_be_read(cloud, harness):
    cloud.get_replies[f"/api/IotSwitches/{LAMP}"] = [502] * 100
    status, lines = await harness([["turn_off", {"device": "Study Lamp"}]])
    assert status == 1 and lines[-1].startswith("NOT STARTED")
    assert cloud.patches() == []


async def test_a_read_that_keeps_failing_stops_the_run_and_the_restore_waits_it_out(cloud, harness):
    """Reads are retried every 5 s for 3 minutes (37 tries); then the run stops. The
    restore retries too, so the 3 more server errors only delay it."""

    def fail_reads(item):
        if item == ("PATCH", f"/api/IotSwitches/{LAMP}", {"power": "OFF"}):
            cloud.get_replies[f"/api/IotSwitches/{LAMP}"] = [502] * 40

    cloud.timeline.hooks.append(fail_reads)
    status, lines = await harness(
        [["turn_off", {"device": "Study Lamp"}], ["turn_off", {"device": "Den Fan"}]]
    )
    assert status == 2
    assert any(line.startswith("STOPPED: read light") for line in lines)
    assert restored_lines(lines) == ALL_RESTORED
    assert cloud.patches() == [(LAMP, {"power": "OFF"}), (LAMP, {"power": "ON"})]
    assert cloud.get_replies[f"/api/IotSwitches/{LAMP}"] == []


async def test_the_limit_stops_the_run_but_never_the_restore(cloud, harness):
    status, lines = await harness(
        [["turn_off", {"device": "Study Lamp"}], ["turn_on", {"device": "Study Lamp"}],
         ["turn_off", {"device": "Den Fan"}]],
        "--limit", "1",
    )  # fmt: skip
    assert status == 2
    assert any("limit of 1" in line for line in lines)
    assert cloud.patches() == [(LAMP, {"power": "OFF"}), (LAMP, {"power": "ON"})]  # the restore
    assert restored_lines(lines) == ALL_RESTORED


async def test_one_failed_restore_does_not_skip_the_other(cloud, harness):
    cloud.patch_replies[LAMP] = [200, 400]  # the call, then the restore
    status, lines = await harness(
        [["turn_off", {"device": "Study Lamp"}], ["turn_off", {"device": "Den Fan"}]]
    )
    assert status == 1
    assert restored_lines(lines) == ["NOT RESTORED light: Study Lamp", "RESTORED fan: Den Fan"]
    assert state(cloud, FAN) == ORIGINAL["fan"]


async def test_a_restore_that_cannot_reach_the_cloud_is_tried_again(cloud, harness):
    cloud.patch_replies[LAMP] = [200, httpx2.ConnectError, 503, httpx2.ConnectTimeout]
    status, lines = await harness([["turn_off", {"device": "Study Lamp"}]])
    assert status == 0 and restored_lines(lines) == ALL_RESTORED
    assert state(cloud, LAMP) == ORIGINAL["light"]


async def test_an_interrupted_run_still_restores(cloud, harness):
    """Ctrl-C reaches the run as a cancellation of its task."""
    cloud.patch_replies[FAN] = [HANG]
    from leviton_mcp.leviton.adapter import Timings

    task = asyncio.create_task(
        harness(
            [["turn_off", {"device": "Study Lamp"}], ["turn_off", {"device": "Den Fan"}]],
            timings=Timings(request=30.0, retry_pause=0.05),
        )  # fmt: skip
    )
    await asyncio.wait_for(
        cloud.timeline.reached(("PATCH", f"/api/IotSwitches/{FAN}", {"power": "OFF"})), 5
    )
    task.cancel()
    status, lines = await asyncio.wait_for(task, 5)
    assert status == 2 and "STOPPED: interrupted" in lines
    assert restored_lines(lines) == ALL_RESTORED
    assert state(cloud, LAMP) == ORIGINAL["light"]


async def test_a_dry_run_sends_no_patch(cloud, harness):
    status, lines = await harness(
        [["turn_off", {"device": "Study Lamp"}],
         ["set_speed", {"device": "Den Fan", "speed": "low"}]],
        "--dry-run",
    )  # fmt: skip
    assert status == 0 and restored_lines(lines) == ALL_RESTORED
    assert cloud.patches() == []
    assert sum("DRY RUN" in line for line in lines) == 2


# --- the guards ------------------------------------------------------------------------


@pytest.fixture
def guard(tmp_path):
    targets = [live.Target("light", "Study Lamp", "Study", "201", "ON", 40),
               live.Target("fan", "Den Fan", "Den", "202", "ON", 50)]  # fmt: skip
    harness = live.Harness(tmp_path, targets, limit=2, echo=lambda line: None)
    harness.names_seen = {"201": "Study Lamp", "202": "Den Fan"}
    return harness


@pytest.mark.parametrize(
    ("path", "body", "why"),
    [
        ("/api/IotSwitches/203", {"power": "ON"}, "not one of the two"),
        ("/api/IotWhems/201", {"power": "ON"}, "not one of the two"),
        ("/api/IotSwitches/201", {"power": "ON", "brightness": 5}, "not one field"),
        ("/api/IotSwitches/201", {"identify": 3}, "not allowed"),
        ("/api/IotSwitches/201", {"brightness": 0}, "not allowed"),
        ("/api/IotSwitches/202", {"brightness": 60}, "not allowed"),  # a fan: speeds only
    ],
)
def test_the_guard_refuses_any_other_command_request(guard, path, body, why):
    with pytest.raises(live.Refused, match=why):
        guard.check_command(path, json.dumps(body).encode())
    assert why in guard.refused


def test_the_guard_needs_the_servers_fresh_read_of_that_name(guard):
    guard.names_seen = {"201": "Study Lamp (old)"}
    with pytest.raises(live.Refused, match="fresh read"):
        guard.check_command("/api/IotSwitches/201", b'{"power": "OFF"}')


def test_the_guard_counts_command_requests_per_device(guard):
    for _ in range(2):
        guard.check_command("/api/IotSwitches/201", b'{"power": "OFF"}')
    guard.check_command("/api/IotSwitches/202", b'{"brightness": 25}')
    with pytest.raises(live.Refused, match="limit of 2"):
        guard.check_command("/api/IotSwitches/201", b'{"power": "ON"}')


@pytest.mark.parametrize(
    ("role", "body"),
    [("light", {"power": "OFF"}), ("light", {"brightness": 41}), ("fan", {"brightness": 40})],
)
def test_the_restore_may_send_only_a_saved_value(guard, role, body):
    target = next(t for t in guard.targets if t.role == role)
    with pytest.raises(live.Stop, match="not a saved value"):
        guard.check_restore(target, body)
    guard.check_restore(target, {"power": "ON"})  # the saved values pass, at any count
    guard.check_restore(target, {"brightness": target.brightness})


def test_a_websocket_is_refused_and_logged(guard):
    import websockets.asyncio.client

    live.refuse_websockets(guard)
    with pytest.raises(RuntimeError, match="must not open a websocket"):
        websockets.asyncio.client.connect("wss://socket.example.invalid")
    assert '"kind": "ws-refused"' in (guard.out / "run.jsonl").read_text()
