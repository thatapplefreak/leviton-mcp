"""The research harness that drives the server against two real devices
(`research/tools/server_live.py`), run here only against the fake cloud: it refuses to
start unless it can restore, it always restores both devices, also on real signals, and
its guards hold."""

import asyncio
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import pytest

from leviton_mcp.leviton.adapter import Timings

from .cloud import HANG, TOKEN, login_response, switch
from .conftest import FAST
from .harness_child import load_harness

live = load_harness()
REPO = Path(__file__).parents[1]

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

    async def run(calls, *extra, out=None, light="Study Lamp", timings=FAST, fake=None):
        lines: list[str] = []
        argv = ["--out", str(out or tmp_path / "run"), "--room", "Study", "--light", light,
                "--fan", "Den Fan", "--fan-room", "Den", *extra, json.dumps(calls)]  # fmt: skip
        fake = fake or FakeTime()
        status = await live.run(
            live.parse(argv),
            inner=cloud.transport(),
            token_file=token_file,
            timings=timings,
            samples_dir=tmp_path,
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
        (lambda cloud: cloud.switch(LAMP).update(customType="plugin"), "Study Lamp"),  # appliance
        (lambda cloud: cloud.switch(LAMP).update(customType="fireplace"), "Study Lamp"),
        (lambda cloud: cloud.switch(LAMP).update(customType="exhaust-fan"), "Study Lamp"),
        (lambda cloud: cloud.switch(LAMP).update(model="D215S", canSetLevel=False),
         "Study Lamp"),  # cannot dim
        (lambda cloud: cloud.switch(FAN).update(customType="exhaust-fan", model="D215S",
                                                canSetLevel=False), "Study Lamp"),  # no fan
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
    cloud.patch_replies[LAMP] = [200, 400, 400]  # the call, the restore, the second try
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


@pytest.mark.parametrize("where", ["outside", "itself"])
async def test_it_refuses_a_folder_outside_the_git_ignored_samples(cloud, harness, tmp_path, where):
    out = tmp_path.parent / "elsewhere" if where == "outside" else tmp_path
    status, lines = await harness([["list_devices", {}]], out=out)
    assert status == 1 and "must be a new folder inside" in lines[-1]
    assert cloud.sent == [] and not (tmp_path.parent / "elsewhere").exists()


def test_the_samples_folder_is_the_git_ignored_one():
    assert live.SAMPLES == REPO / "research" / "samples"
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", str(live.SAMPLES / "any-run" / "run.jsonl")], cwd=REPO
    )
    assert ignored.returncode == 0


class LateChange(FakeTime):
    """While the harness waits before its second check, the cloud applies a slow request."""

    def __init__(self, cloud, change) -> None:
        super().__init__()
        self.cloud, self.change, self.waits = cloud, change, []

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        if seconds == 15:
            self.change(self.cloud)
        await super().sleep(seconds)


async def test_after_15_seconds_both_are_checked_again_and_restored_once_more(cloud, harness):
    fake = LateChange(cloud, lambda cloud: cloud.switch(LAMP).update(power="OFF"))
    status, lines = await harness([["turn_off", {"device": "Study Lamp"}]], fake=fake)
    assert 15 in fake.waits
    assert status == 0 and restored_lines(lines) == ALL_RESTORED
    assert cloud.patches() == [(LAMP, {"power": "OFF"}), (LAMP, {"power": "ON"}),
                               (LAMP, {"power": "ON"})]  # fmt: skip
    assert state(cloud, LAMP) == ORIGINAL["light"]


async def test_a_late_change_that_cannot_be_undone_is_not_restored(cloud, harness):
    cloud.patch_replies[FAN] = [200, 200, 400]  # the call, the restore, the second restore
    fake = LateChange(cloud, lambda cloud: cloud.switch(FAN).update(brightness=75))
    status, lines = await harness([["turn_off", {"device": "Den Fan"}]], fake=fake)
    assert status == 1
    assert restored_lines(lines) == ["RESTORED light: Study Lamp", "NOT RESTORED fan: Den Fan"]


async def test_the_time_limit_stops_the_calls_and_restores(cloud, harness, tmp_path):
    cloud.patch_replies[FAN] = [HANG]
    status, lines = await harness(
        [["turn_off", {"device": "Study Lamp"}], ["turn_off", {"device": "Den Fan"}]],
        "--max-minutes", "0.01",
        timings=Timings(request=30.0, retry_pause=0.05),
    )  # fmt: skip
    assert status == 2
    assert "STOPPED: the time limit of 0.01 minutes was reached" in lines
    assert restored_lines(lines) == ALL_RESTORED
    record = json.loads((tmp_path / "run" / "restore.json").read_text())
    assert record == {role: {"restored": True, "original": ORIGINAL[role]} for role in ORIGINAL}


# --- real signals, in a process of its own ----------------------------------------------------

TWO_CALLS = [["turn_off", {"device": "Study Lamp"}], ["turn_off", {"device": "Den Fan"}]]
IN_A_CALL = [202, {"power": "OFF"}, 5]  # the fan's command, in flight
IN_LIGHT_RESTORE = [201, {"power": "ON"}, 1.5]
IN_FAN_RESTORE = [202, {"power": "ON"}, 1.5]
CONTINUING = "received: the restore is continuing, and ends with RESTORED or NOT RESTORED"
FINAL = {"201": {"power": "ON", "brightness": 40}, "202": {"power": "ON", "brightness": 50}}


def leftover_token_dirs(tmpdir: Path) -> list[Path]:
    return sorted(tmpdir.glob(f"{live.LIVE_TMP_PREFIX}*"))


def run_child(slow, signals, *, hang_gets=False, circuit=False, calls=None):
    """Run the harness in its own process; send each (marker, signal) when the marker is
    printed. Returns (exit status, printed lines, error output)."""
    tmpdir = Path(tempfile.mkdtemp(prefix="harness-test-tmp-"))
    config = {
        "calls": calls or TWO_CALLS,
        "slow": slow,
        "hang_gets": hang_gets,
        "circuit": circuit,
    }
    env = os.environ.copy()
    env["TMPDIR"] = str(tmpdir)
    child = subprocess.Popen(
        [sys.executable, "-m", "tests.harness_child", json.dumps(config)],
        cwd=REPO,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    watchdog = threading.Timer(60, child.kill)
    watchdog.start()
    lines, pending = [], list(signals)
    copies: list[tuple[Path, int, int, int]] = []
    assert child.stdout is not None and child.stderr is not None
    for line in child.stdout:
        lines.append(line.rstrip("\n"))
        # Record the copy before the signal: cleanup can remove it as soon as the
        # child handles SIGINT or SIGTERM, and a later line can race that removal.
        if not copies:
            for folder in leftover_token_dirs(tmpdir):
                for path in folder.rglob("token.json"):
                    try:
                        copies.append(
                            (
                                path,
                                stat.S_IMODE(path.stat().st_mode),
                                stat.S_IMODE(path.parent.stat().st_mode),
                                stat.S_IMODE(folder.stat().st_mode),
                            )
                        )
                    except FileNotFoundError:
                        continue
        while pending and pending[0][0] in line:
            os.kill(child.pid, pending.pop(0)[1])
    status = child.wait()
    watchdog.cancel()
    errors = child.stderr.read()
    leftovers = leftover_token_dirs(tmpdir)
    shutil.rmtree(tmpdir, ignore_errors=True)
    assert pending == [], (lines, errors)
    assert leftovers == [], leftovers
    return status, lines, errors, copies


def check_restored(status, lines, errors, expected_status):
    assert status == expected_status, (lines, errors)
    assert "Traceback" not in errors, errors
    final, problems = lines[-2], lines[-1]
    assert lines[-4:-2] == ALL_RESTORED, lines
    assert json.loads(final.removeprefix("FINAL ")) == FINAL
    assert json.loads(problems.removeprefix("PROBLEMS ")) == []


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_during_a_call_stops_the_calls_and_restores(number):
    status, lines, errors, copies = run_child([IN_A_CALL], [("SLOW 202", number)])
    check_restored(status, lines, errors, 2)
    assert f"STOPPED: interrupted ({number.name})" in lines
    assert copies, "the token copy was never written"


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
@pytest.mark.parametrize("during", [IN_LIGHT_RESTORE, IN_FAN_RESTORE])
def test_a_signal_during_a_restore_does_not_stop_it(number, during):
    status, lines, errors, _copies = run_child([during], [(f"SLOW {during[0]}", number)])
    check_restored(status, lines, errors, 0)
    assert any(f"{number.name} {CONTINUING}" in line for line in lines), lines


def test_two_signals_in_a_row_during_a_call():
    status, lines, errors, _copies = run_child(
        [IN_A_CALL], [("SLOW 202", signal.SIGINT), ("SLOW 202", signal.SIGTERM)]
    )
    check_restored(status, lines, errors, 2)


def test_a_signal_during_a_call_then_another_during_the_restore():
    status, lines, errors, _copies = run_child(
        [IN_A_CALL, IN_LIGHT_RESTORE],
        [("SLOW 202", signal.SIGINT), ("SLOW 201", signal.SIGINT)],
    )
    check_restored(status, lines, errors, 2)
    assert any(f"SIGINT {CONTINUING}" in line for line in lines), lines


def test_two_signals_in_a_row_during_a_restore():
    status, lines, errors, _copies = run_child(
        [IN_LIGHT_RESTORE], [("SLOW 201", signal.SIGTERM), ("SLOW 201", signal.SIGINT)]
    )
    check_restored(status, lines, errors, 0)


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_a_signal_during_startup_removes_the_token_copy(number):
    status, lines, errors, copies = run_child(
        [], [("HUNG GET", number)], hang_gets=True, calls=[["list_devices", {}]]
    )
    assert status == 2, (lines, errors)
    assert "Traceback" not in errors, errors
    assert f"STOPPED: interrupted ({number.name})" in lines
    assert copies, "the token copy was never written"
    for _path, file_mode, state_mode, dir_mode in copies:
        assert file_mode == 0o600
        assert state_mode == 0o700
        assert dir_mode == 0o700


def test_a_signal_during_circuit_startup_removes_the_token_copy():
    status, lines, errors, copies = run_child(
        [],
        [("HUNG GET", signal.SIGTERM)],
        hang_gets=True,
        circuit=True,
        calls=[["list_panels", {}]],
    )
    assert status == 2, (lines, errors)
    assert "Traceback" not in errors, errors
    assert "STOPPED: interrupted (SIGTERM)" in lines
    assert copies, "the token copy was never written"


def _dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def test_startup_removes_a_stale_token_dir_from_a_dead_run(tmp_path):
    stale = tmp_path / f"{live.LIVE_TMP_PREFIX}stale"
    stale.mkdir(mode=0o700)
    (stale / live.LIVE_TMP_PID).write_text(str(_dead_pid()))
    leftover = stale / "state"
    leftover.mkdir(mode=0o700)
    (leftover / "token.json").write_text("{}")
    live.sweep_stale_live_dirs(tmp_path)
    assert not stale.exists()


def test_startup_leaves_a_live_harness_dir_alone(tmp_path):
    held = tmp_path / f"{live.LIVE_TMP_PREFIX}held"
    held.mkdir(mode=0o700)
    holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        (held / live.LIVE_TMP_PID).write_text(str(holder.pid))
        live.sweep_stale_live_dirs(tmp_path)
        assert held.exists()
    finally:
        holder.kill()
        holder.wait()


async def test_a_normal_run_removes_the_token_copy(cloud, harness, tmp_path, monkeypatch):
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    status, lines = await harness([["list_devices", {}]])
    assert status == 0 and restored_lines(lines) == ALL_RESTORED
    assert leftover_token_dirs(scratch) == []


@pytest.mark.parametrize("icon", ["dimmer", "table-lamp", "pendant", None])
async def test_a_dimmable_light_by_the_kind_rule_is_accepted_as_the_light(cloud, harness, icon):
    """A generic icon such as "dimmer" gives a light by the default rule."""
    cloud.switch(LAMP)["customType"] = icon
    status, lines = await harness([["turn_off", {"device": "Study Lamp"}]])
    assert status == 0 and restored_lines(lines) == ALL_RESTORED


@pytest.mark.parametrize(
    ("change", "light", "found"),
    [
        (lambda cloud: cloud.switch(LAMP).update(customType="fireplace"), "Study Lamp",
         "its kind is open_flame_appliance, dimmable"),
        (lambda cloud: cloud.switch(LAMP).update(customType="exhaust-fan"), "Study Lamp",
         "its kind is appliance, dimmable"),
        (lambda cloud: cloud.switch(FAN).update(residentialRoomId=11), "Den Fan",
         "its kind is fan, not dimmable"),
        (lambda cloud: cloud.switch(LAMP).update(model="D215S", canSetLevel=False),
         "Study Lamp", "its kind is light, not dimmable"),
    ],
)  # fmt: skip
async def test_the_refusal_says_what_the_light_is(cloud, harness, change, light, found):
    change(cloud)
    status, lines = await harness([["list_devices", {}]], light=light)
    assert status == 1
    assert lines[-1] == f"NOT STARTED: the light is not a dimmable light: {found}"
    assert cloud.patches() == []
