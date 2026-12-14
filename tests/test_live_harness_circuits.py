"""The research harness's circuit mode (`research/tools/server_live.py --circuit`), run here
only against the fake cloud: it switches one named circuit through the server's own tools,
stops as soon as the panel did not report what was asked, never sends one direction twice
in a row, and says last whether the circuit is as it started."""

import json
import os
import signal
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import pytest

from .cloud import TOKEN, PanelReport, login_response
from .conftest import FAST
from .harness_child import load_harness
from .test_circuits import BARN_LIGHTS, SAUNA, home  # noqa: F401 (the invented home)

live = load_harness()

OFF, ON = {"remoteTrip": True}, {"remoteOn": True}
SWITCH_OFF = ["switch_off_circuit", {"circuit": "Sauna"}]
SWITCH_ON = ["switch_on_circuit", {"circuit": "Sauna"}]
LIST = ["list_panels", {}]
LC1 = [LIST, SWITCH_OFF, LIST, SWITCH_OFF, SWITCH_ON, LIST]
AS_STARTED = "CIRCUIT Sauna: as it started (on)"
STOPPED_AS_STARTED = "CIRCUIT Sauna: as it started (on); the run stopped early, check the log"
LEFT_OFF = (
    "CIRCUIT Sauna: NOT as it started: it was on and is now remotely_off. Switch it on from "
    "the brand's app, and confirm it at the panel."
)
WARNING = (
    "WARNING: the circuit is remotely off. Its handle still shows on: it must not be treated "
    "as safe to work on."
)


class FakeTime:
    """The harness's sleep: waiting records the wait and returns at once. *during_wait* runs
    at the first wait (the panel reporting late, for example)."""

    def __init__(self, during_wait=None) -> None:
        self.waits: list[float] = []
        self.during_wait = during_wait

    async def sleep(self, seconds: float) -> None:
        if not self.waits and self.during_wait is not None:
            self.during_wait()
        self.waits.append(seconds)


@pytest.fixture
def token_file(tmp_path) -> Path:
    path = tmp_path / "token.json"
    created = datetime.now(UTC).isoformat()  # the harness runs on the real clock
    path.write_text(json.dumps(login_response(created=created)))
    return path


@pytest.fixture
def harness(cloud, tmp_path, token_file):
    """Run the harness in circuit mode; returns (exit status, printed lines)."""

    async def run(calls, *extra, circuit="Sauna", out=None, fake=None):
        lines: list[str] = []
        argv = ["--out", str(out or tmp_path / "run"), "--circuit", circuit, *extra,
                json.dumps(calls)]  # fmt: skip
        status = await live.run(
            live.parse(argv),
            inner=cloud.transport(),
            token_file=token_file,
            timings=FAST,
            samples_dir=tmp_path,
            echo=lines.append,
            sleep=(fake or FakeTime()).sleep,
        )
        return status, lines

    return run


def calls_logged(tmp_path) -> list[dict]:
    lines = (tmp_path / "run" / "run.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines if json.loads(line)["kind"] == "call"]


# --- runs --------------------------------------------------------------------------------


async def test_the_live_check_run_switches_off_then_on_once_each(cloud, harness, tmp_path):
    fake = FakeTime()
    status, lines = await harness(LC1, fake=fake)
    assert status == 0
    assert lines[-1] == AS_STARTED
    assert cloud.circuit_patches() == [(SAUNA, OFF), (SAUNA, ON)]
    calls = calls_logged(tmp_path)
    outcomes = [(c["result"].get("outcome"), c["result"].get("reason")) for c in calls]
    assert outcomes == [(None, None), ("reported", None), (None, None),
                        ("not_sent", "already_off"), ("reported", None), (None, None)]  # fmt: skip
    assert calls[1]["before"]["remoteState"] == "RemoteON"
    assert calls[1]["after"]["remoteState"] == "RemoteOFF"
    assert fake.waits == [5.0] * 6  # 30 s of reads after the calls, for a late report
    log = (tmp_path / "run" / "run.jsonl").read_text()
    assert TOKEN not in log and TOKEN not in "\n".join(lines)
    assert {s.method for s in cloud.sent} <= {"GET", "PATCH"}


async def test_a_circuit_left_remotely_off_is_not_as_it_started(cloud, harness):
    status, lines = await harness([SWITCH_OFF])
    assert status == 1
    assert lines[-2:] == [WARNING, LEFT_OFF]


async def test_no_report_stops_the_run_and_sends_nothing_more(cloud, harness, tmp_path):
    cloud.panel_reports[SAUNA] = PanelReport(never=True)
    status, lines = await harness(LC1)
    assert status == 2
    assert cloud.circuit_patches() == [(SAUNA, OFF)]  # never the second switch-off
    assert "STOPPED: switch_off_circuit ended accepted (not_reported): check the circuit" in lines
    assert len(calls_logged(tmp_path)) == 2
    assert lines[-1] == STOPPED_AS_STARTED


async def test_a_late_report_after_the_run_is_seen_and_said(cloud, harness):
    cloud.panel_reports[SAUNA] = PanelReport(never=True)
    fake = FakeTime(lambda: cloud.circuit(SAUNA).update(remoteState="RemoteOFF"))
    status, lines = await harness(LC1, fake=fake)
    assert status == 1
    assert cloud.circuit_patches() == [(SAUNA, OFF)]
    assert lines[-2:] == [WARNING, LEFT_OFF]


@pytest.mark.parametrize(
    ("reply", "ended"),
    [(503, "unknown (cloud_error)"), (httpx2.ReadTimeout, "unknown (no_answer_from_cloud)"),
     (400, "failed (cloud_refused)"), (401, "failed (sign_in_rejected)")],
)  # fmt: skip
async def test_an_unknown_or_refused_request_stops_the_run(cloud, harness, reply, ended):
    cloud.circuit_patch_replies[SAUNA] = [reply]
    status, lines = await harness(LC1)
    assert status == 2
    assert f"STOPPED: switch_off_circuit ended {ended}: check the circuit" in lines
    assert cloud.circuit_patches() == [(SAUNA, OFF)]
    assert lines[-1] == STOPPED_AS_STARTED


async def test_an_unknown_request_the_panel_acted_on_is_not_as_it_started(cloud, harness):
    from .cloud import AppliedThen

    cloud.circuit_patch_replies[SAUNA] = [AppliedThen(502)]
    cloud.panel_reports[SAUNA] = PanelReport(never=True)
    fake = FakeTime(lambda: cloud.circuit(SAUNA).update(remoteState="RemoteOFF"))
    status, lines = await harness(LC1, fake=fake)
    assert status == 1 and lines[-1] == LEFT_OFF
    assert cloud.circuit_patches() == [(SAUNA, OFF)]


async def test_an_interrupted_run_stops_and_still_says_how_the_circuit_is(cloud, harness):
    """A real SIGINT, sent to this process while the request is in flight: the harness's
    handler takes it, the calls stop, and the panel's report is seen afterwards."""
    sent = []

    def interrupt(item):
        if not sent and item[0] == "PATCH":
            sent.append(item)
            os.kill(os.getpid(), signal.SIGINT)

    cloud.timeline.hooks.append(interrupt)
    status, lines = await harness(LC1)
    assert "STOPPED: interrupted (SIGINT)" in lines
    assert cloud.circuit_patches() == [(SAUNA, OFF)]
    assert status == 1 and lines[-2:] == [WARNING, LEFT_OFF]


async def test_a_dry_run_sends_no_patch(cloud, harness):
    status, lines = await harness([LIST, SWITCH_OFF, SWITCH_ON], "--dry-run")
    assert cloud.circuit_patches() == []
    assert sum("DRY RUN" in line for line in lines) == 1  # the switch-on: already on
    assert status == 0 and lines[-1] == AS_STARTED


async def test_a_dry_run_stops_at_a_repeat_since_nothing_was_switched(cloud, harness):
    status, lines = await harness(LC1, "--dry-run")
    assert cloud.circuit_patches() == []
    assert "   GUARD REFUSED: a PATCH for a call expected to send nothing" in lines
    assert status == 2 and lines[-1] == STOPPED_AS_STARTED


# --- the limit and repeats -------------------------------------------------------------


async def test_the_run_limit_defaults_to_the_circuit_commands_listed(cloud, harness):
    status, lines = await harness([SWITCH_OFF, SWITCH_ON, SWITCH_OFF])
    assert cloud.circuit_patches() == [(SAUNA, OFF), (SAUNA, ON), (SAUNA, OFF)]
    assert status == 1 and lines[-1] == LEFT_OFF


async def test_a_smaller_run_limit_stops_the_run(cloud, harness, tmp_path):
    status, lines = await harness([SWITCH_OFF, SWITCH_ON, SWITCH_OFF], "--circuit-limit", "2")
    assert any("limit of 2 PATCHes" in line for line in lines)
    assert cloud.circuit_patches() == [(SAUNA, OFF), (SAUNA, ON)]
    third = calls_logged(tmp_path)[-1]["result"]
    assert (third["outcome"], third["reason"]) == ("not_sent", "could_not_connect")
    assert status == 2 and lines[-1] == STOPPED_AS_STARTED


async def test_a_repeat_ends_not_sent_and_the_run_goes_on(cloud, harness):
    status, lines = await harness([SWITCH_OFF, SWITCH_OFF, SWITCH_ON])
    assert cloud.circuit_patches() == [(SAUNA, OFF), (SAUNA, ON)]
    assert status == 0 and lines[-1] == AS_STARTED


async def test_a_repeat_that_would_send_is_refused_and_stops_the_run(cloud, harness, tmp_path):
    """The first switch-off is not sent (the remote switch is still changing); by the second,
    the circuit is on, so the repeat would be the request that goes out. The guard refuses
    it and the run stops."""
    cloud.circuit(SAUNA)["remoteState"] = "RemotePENDINGOFF"
    panel_reads = []

    def settle_before_the_second_call(item):
        if item == ("GET", "/api/Residences/4101/iotWhems"):
            panel_reads.append(item)
            if len(panel_reads) == 3:  # the start, the first call, the second call
                cloud.circuit(SAUNA)["remoteState"] = "RemoteON"

    cloud.timeline.hooks.append(settle_before_the_second_call)
    status, lines = await harness([SWITCH_OFF, SWITCH_OFF, SWITCH_ON])
    assert cloud.circuit_patches() == []
    assert "   GUARD REFUSED: a PATCH for a call expected to send nothing" in lines
    assert len(calls_logged(tmp_path)) == 2
    assert status == 1  # it started unknown and is now on: not as it started
    assert lines[-1] == (
        "CIRCUIT Sauna: NOT as it started: it was unknown and is now on. Check it in the "
        "brand's app, and confirm it at the panel."
    )


async def test_the_same_direction_three_times_in_a_row_is_refused(cloud, harness):
    status, lines = await harness([SWITCH_OFF, LIST, SWITCH_OFF, SWITCH_OFF])
    assert status == 1 and lines[-1] == "NOT STARTED: switch_off_circuit three times in a row"
    assert cloud.sent == []


# --- refusals at the start ---------------------------------------------------------------


async def test_the_panel_is_needed_when_two_panels_share_the_name(cloud, harness):
    status, lines = await harness([["switch_off_circuit", {"circuit": "Lights"}]],
                                  circuit="Lights")  # fmt: skip
    assert status == 1 and lines[-1].startswith("NOT STARTED: 2 circuits match")
    assert cloud.circuit_patches() == []


async def test_with_its_panel_a_shared_name_is_one_circuit(cloud, harness):
    status, lines = await harness(
        [["switch_off_circuit", {"circuit": "Lights", "panel": "Barn Panel"}],
         ["switch_on_circuit", {"circuit": "Lights", "panel": "Barn Panel"}]],
        "--panel", "Barn Panel", circuit="Lights",
    )  # fmt: skip
    assert status == 0 and lines[-1] == "CIRCUIT Lights: as it started (on)"
    assert cloud.circuit_patches() == [(BARN_LIGHTS, OFF), (BARN_LIGHTS, ON)]


@pytest.mark.parametrize(
    "circuit",
    ["sauna",  # the name must match exactly, case kept
     "Dryer",  # not metered
     "Workshop Outlets",  # metered, not offered for remote switching
     "Nowhere"],
)  # fmt: skip
async def test_it_refuses_to_start_unless_the_name_is_one_switchable_circuit(
    cloud, harness, circuit
):
    status, lines = await harness([LIST], circuit=circuit)
    assert status == 1 and lines[-1].startswith("NOT STARTED")
    assert cloud.circuit_patches() == [] and cloud.patches() == []


@pytest.mark.parametrize(
    "call",
    [
        ["switch_off_circuit", {"circuit": "Kiln"}],
        ["switch_off_circuit", {"circuit": "sauna"}],
        ["switch_off_circuit", {"circuit": "Sauna", "panel": "House Panel"}],
        ["switch_on_circuit", {"circuit": "Sauna", "extra": 1}],
        ["turn_off", {"device": "Study Lamp"}],
        ["set_device_kind", {"device": "Study Lamp", "kind": "fan"}],
        ["mystery", {}],
    ],
)
async def test_it_refuses_calls_for_anything_but_the_circuit(cloud, harness, call):
    status, lines = await harness([LIST, call])
    assert status == 1 and lines[-1].startswith("NOT STARTED")
    assert cloud.sent == []


@pytest.mark.parametrize(
    "extra", [["--light", "Study Lamp"], ["--room", "Study"], ["--fan", "Den Fan"]]
)
def test_circuit_mode_takes_no_device_options(extra):
    with pytest.raises(SystemExit):
        live.parse(["--out", "x", "--circuit", "Sauna", *extra, "[]"])


def test_device_mode_still_needs_its_options():
    with pytest.raises(SystemExit):
        live.parse(["--out", "x", "--room", "Study", "--light", "Study Lamp", "[]"])
    with pytest.raises(SystemExit):
        live.parse(["--out", "x", "--room", "Study", "--light", "Study Lamp",
                    "--fan", "Den Fan", "--panel", "House Panel", "[]"])  # fmt: skip


async def test_it_refuses_a_folder_outside_the_git_ignored_samples(cloud, harness, tmp_path):
    status, lines = await harness(LC1, out=tmp_path.parent / "elsewhere")
    assert status == 1 and "must be a new folder inside" in lines[-1]
    assert cloud.sent == []


# --- the guard -------------------------------------------------------------------------


@pytest.fixture
def guard(tmp_path):
    harness = live.CircuitHarness(tmp_path, "Sauna", None, limit=2, echo=lambda line: None)
    harness.key, harness.hub = SAUNA, "1000_AAAA_0001"
    harness.names_seen = {SAUNA: "Sauna"}
    return harness


PATH = f"/api/ResidentialBreakers/{SAUNA}"


@pytest.mark.parametrize(
    ("path", "body", "why"),
    [
        (f"/api/ResidentialBreakers/{BARN_LIGHTS}", OFF, "the one circuit"),
        ("/api/IotSwitches/201", {"power": "OFF"}, "the one circuit"),
        ("/api/IotWhems/1000_AAAA_0001", {"bandwidth": 1}, "the one circuit"),
        (PATH, {"remoteTrip": False}, "not allowed"),
        (PATH, {"remoteTrip": 1}, "not allowed"),
        (PATH, {"remoteOn": "true"}, "not allowed"),
        (PATH, {"remoteTrip": True, "remoteOn": True}, "not allowed"),
        (PATH, {"locked": True}, "not allowed"),
    ],
)
def test_the_guard_refuses_any_other_circuit_request(guard, path, body, why):
    with pytest.raises(live.Refused, match=why):
        guard.check_command(path, json.dumps(body).encode())
    assert why in guard.refused and guard.sent == 0


def test_the_guard_needs_the_servers_fresh_read_of_that_name(guard):
    guard.names_seen = {SAUNA: "Sauna (renamed)"}
    with pytest.raises(live.Refused, match="fresh read"):
        guard.check_command(PATH, b'{"remoteTrip": true}')


def fresh_call(guard, call=None):
    guard.new_call(call)
    guard.names_seen = {SAUNA: "Sauna"}


def test_the_guard_allows_one_request_per_call_and_the_run_limit(guard):
    assert guard.check_command(PATH, b'{"remoteTrip": true}') == OFF
    with pytest.raises(live.Refused, match="second circuit PATCH in one call"):
        guard.check_command(PATH, b'{"remoteOn": true}')
    fresh_call(guard)
    guard.check_command(PATH, b'{"remoteOn": true}')
    fresh_call(guard)
    with pytest.raises(live.Refused, match="limit of 2"):
        guard.check_command(PATH, b'{"remoteTrip": true}')


def test_the_guard_never_passes_one_direction_twice_in_a_row(guard):
    guard.limit = 5
    guard.check_command(PATH, b'{"remoteTrip": true}')
    fresh_call(guard)
    with pytest.raises(live.Refused, match="second switch-off PATCH in a row"):
        guard.check_command(PATH, b'{"remoteTrip": true}')


def test_the_guard_refuses_any_request_for_a_repeat(guard):
    fresh_call(guard, live.CircuitCall("switch_on_circuit", {"circuit": "Sauna"}, repeat=True))
    with pytest.raises(live.Refused, match="expected to send nothing"):
        guard.check_command(PATH, b'{"remoteOn": true}')


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "OPTIONS"])
async def test_the_guard_lets_only_get_and_patch_through(guard, method):
    reached = []

    def inner(request):
        reached.append(request)
        return httpx2.Response(200, json=[])

    transport = live.CircuitGuardTransport(guard, httpx2.MockTransport(inner))
    async with httpx2.AsyncClient(transport=transport, base_url=live.BASE) as client:
        with pytest.raises(live.Refused):
            await client.request(method, "/Person/login", json={"email": "x"})
        await client.get(f"/IotWhems/{guard.hub}/residentialBreakers")
    assert [r.method for r in reached] == ["GET"]
    assert guard.refused == f"{method} refused"
