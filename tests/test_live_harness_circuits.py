"""The research harness's circuit mode (`research/tools/server_live.py --circuit`), run here
only against the fake cloud: it switches one named circuit through the server's own tools,
and its guards let nothing else through."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from .cloud import TOKEN, login_response
from .conftest import FAST
from .harness_child import load_harness
from .test_circuits import BARN_LIGHTS, SAUNA, home  # noqa: F401 (the invented home)

live = load_harness()

LC1 = [
    ["list_panels", {}],
    ["switch_off_circuit", {"circuit": "Sauna"}],
    ["switch_off_circuit", {"circuit": "Sauna"}],
    ["switch_on_circuit", {"circuit": "Sauna"}],
    ["list_panels", {}],
]


@pytest.fixture
def token_file(tmp_path) -> Path:
    path = tmp_path / "token.json"
    created = datetime.now(UTC).isoformat()  # the harness runs on the real clock
    path.write_text(json.dumps(login_response(created=created)))
    return path


@pytest.fixture
def harness(cloud, tmp_path, token_file):
    """Run the harness in circuit mode; returns (exit status, printed lines)."""

    async def run(calls, *extra, circuit="Sauna", out=None):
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
        )
        return status, lines

    return run


def calls_logged(tmp_path) -> list[dict]:
    lines = (tmp_path / "run" / "run.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines if json.loads(line)["kind"] == "call"]


async def test_the_live_check_sequence_switches_off_then_on_once_each(cloud, harness, tmp_path):
    status, lines = await harness(LC1)
    assert status == 0
    assert lines[-1] == "CIRCUIT Sauna: on"
    assert cloud.circuit_patches() == [(SAUNA, {"remoteTrip": True}), (SAUNA, {"remoteOn": True})]
    calls = calls_logged(tmp_path)
    assert [c["result"].get("outcome") for c in calls[1:4]] == ["reported", "not_sent", "reported"]
    assert calls[2]["result"]["reason"] == "already_off" and calls[2]["patches"] == []
    assert calls[1]["before"]["remoteState"] == "RemoteON"
    assert calls[1]["after"]["remoteState"] == "RemoteOFF"
    assert [len(c["patches"]) for c in calls] == [0, 1, 0, 1, 0]
    log = (tmp_path / "run" / "run.jsonl").read_text()
    assert TOKEN not in log and TOKEN not in "\n".join(lines)
    assert {s.method for s in cloud.sent} <= {"GET", "PATCH"}


async def test_a_circuit_left_remotely_off_is_said_so_last(cloud, harness):
    status, lines = await harness([["switch_off_circuit", {"circuit": "Sauna"}]])
    assert status == 0
    assert lines[-2].startswith("WARNING: the circuit is left remotely off.")
    assert "must not be treated as safe to work on" in lines[-2]
    assert lines[-1] == "CIRCUIT Sauna: remotely_off"


async def test_the_panel_is_named_when_two_panels_share_the_name(cloud, harness):
    status, lines = await harness([["switch_off_circuit", {"circuit": "Lights"}]],
                                  circuit="Lights")  # fmt: skip
    assert status == 1 and lines[-1].startswith("NOT STARTED: 2 circuits match")
    assert cloud.circuit_patches() == []


async def test_with_its_panel_a_shared_name_is_one_circuit(cloud, harness):
    status, lines = await harness(
        [["switch_off_circuit", {"circuit": "Lights", "panel": "Barn Panel"}]],
        "--panel", "Barn Panel", circuit="Lights",
    )  # fmt: skip
    assert status == 0 and lines[-1] == "CIRCUIT Lights: remotely_off"
    assert cloud.circuit_patches() == [(BARN_LIGHTS, {"remoteTrip": True})]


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
    status, lines = await harness([["list_panels", {}]], circuit=circuit)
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
    status, lines = await harness([["list_panels", {}], call])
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


async def test_the_run_limit_stops_a_third_request(cloud, harness, tmp_path):
    status, lines = await harness(
        [["switch_off_circuit", {"circuit": "Sauna"}], ["switch_on_circuit", {"circuit": "Sauna"}],
         ["switch_off_circuit", {"circuit": "Sauna"}]],
    )  # fmt: skip
    assert status == 2
    assert any("limit of 2 PATCHes" in line for line in lines)
    assert len(cloud.circuit_patches()) == 2
    third = calls_logged(tmp_path)[-1]["result"]
    assert (third["outcome"], third["reason"]) == ("not_sent", "could_not_connect")


async def test_a_dry_run_sends_no_patch(cloud, harness):
    status, lines = await harness(LC1[:2], "--dry-run")
    assert status == 0 and lines[-1] == "CIRCUIT Sauna: on"
    assert cloud.circuit_patches() == []
    assert sum("DRY RUN" in line for line in lines) == 1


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


@pytest.mark.parametrize(
    ("path", "body", "why"),
    [
        (f"/api/ResidentialBreakers/{BARN_LIGHTS}", {"remoteTrip": True}, "the one circuit"),
        ("/api/IotSwitches/201", {"power": "OFF"}, "the one circuit"),
        ("/api/IotWhems/1000_AAAA_0001", {"bandwidth": 1}, "the one circuit"),
        (f"/api/ResidentialBreakers/{SAUNA}", {"remoteTrip": False}, "not allowed"),
        (f"/api/ResidentialBreakers/{SAUNA}", {"remoteTrip": 1}, "not allowed"),
        (f"/api/ResidentialBreakers/{SAUNA}", {"remoteOn": "true"}, "not allowed"),
        (f"/api/ResidentialBreakers/{SAUNA}", {"remoteTrip": True, "remoteOn": True},
         "not allowed"),
        (f"/api/ResidentialBreakers/{SAUNA}", {"locked": True}, "not allowed"),
    ],
)  # fmt: skip
def test_the_guard_refuses_any_other_circuit_request(guard, path, body, why):
    with pytest.raises(live.Refused, match=why):
        guard.check_command(path, json.dumps(body).encode())
    assert why in guard.refused and guard.sent == 0


def test_the_guard_needs_the_servers_fresh_read_of_that_name(guard):
    guard.names_seen = {SAUNA: "Sauna (renamed)"}
    with pytest.raises(live.Refused, match="fresh read"):
        guard.check_command(f"/api/ResidentialBreakers/{SAUNA}", b'{"remoteTrip": true}')


def test_the_guard_allows_one_request_per_call_and_the_run_limit(guard):
    path = f"/api/ResidentialBreakers/{SAUNA}"
    assert guard.check_command(path, b'{"remoteTrip": true}') == {"remoteTrip": True}
    with pytest.raises(live.Refused, match="second circuit PATCH in one call"):
        guard.check_command(path, b'{"remoteOn": true}')
    guard.new_call()
    guard.names_seen = {SAUNA: "Sauna"}
    guard.check_command(path, b'{"remoteOn": true}')
    guard.new_call()
    guard.names_seen = {SAUNA: "Sauna"}
    with pytest.raises(live.Refused, match="limit of 2"):
        guard.check_command(path, b'{"remoteTrip": true}')
