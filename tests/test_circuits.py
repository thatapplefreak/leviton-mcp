"""Circuit switching, through `switch_off_circuit` and `switch_on_circuit`, against the
fake cloud and its fake panel.

The home is invented: step 1's panels plus a two-pole circuit drawing nothing (the
shape tested live), a metered circuit the panel does not offer for remote switching,
one tripped, one off at its handle, one locked, and a name found in both panels.
"""

import asyncio
import json
import logging
from datetime import timedelta

import httpx2
import pytest
from fastmcp import Client

from leviton_mcp.leviton import client as client_module
from leviton_mcp.leviton.adapter import Timings
from leviton_mcp.redact import install_log_scrubbing

from .cloud import (
    BARN_HUB,
    CONNECT_HANG,
    EMAIL,
    FRESH_TOKEN,
    HANG,
    HOUSE_HUB,
    LOST,
    PASSWORD,
    TOKEN,
    AppliedThen,
    PanelReport,
    breaker,
    is_confirmed,
    login_response,
)
from .conftest import NOW, call, code_of, data, error
from .test_surface import CIRCUIT_INSTRUCTIONS

SAUNA, WORKSHOP_OUTLETS, WORKSHOP, KILN, POOL_PUMP = "b30", "b31", "b32", "b33", "b34"
HOUSE_LIGHTS, BARN_LIGHTS = "b35", "b36"
WATER_HEATER, HEAT_PUMP, DRYER, WELL_PUMP = "b11", "b10", "b12", "b20"
HOUSE_LIST = ("GET", f"/api/IotWhems/{HOUSE_HUB}/residentialBreakers")
BARN_LIST = ("GET", f"/api/IotWhems/{BARN_HUB}/residentialBreakers")
PANEL_READ = ("GET", "/api/Residences/4101/iotWhems")
OFF = {"remoteTrip": True}
ON = {"remoteOn": True}


@pytest.fixture(autouse=True)
def home(cloud):
    cloud.breakers[HOUSE_HUB] += [
        breaker(SAUNA, "Sauna", "LB230-GST", 9, 2, 50, 0, 0, HOUSE_HUB),
        breaker(WORKSHOP_OUTLETS, "Workshop Outlets", "LB120-DST", 11, 1, 20, 35, None,
                HOUSE_HUB, remote_capable=False),
        breaker(WORKSHOP, "Workshop", "LB120-DST", 13, 1, 20, 0, None, HOUSE_HUB,
                handle="OverloadTrip"),
        breaker(KILN, "Kiln", "LB250-GST", 15, 2, 50, 0, 0, HOUSE_HUB, handle="ManualOFF"),
        breaker(POOL_PUMP, "Pool Pump", "LB120-DST", 17, 1, 20, 0, None, HOUSE_HUB,
                locked=True),
        breaker(HOUSE_LIGHTS, "Lights", "LB115-DST", 19, 1, 15, 0, None, HOUSE_HUB),
    ]  # fmt: skip
    cloud.breakers[BARN_HUB] += [
        breaker(BARN_LIGHTS, "Lights", "LB115-DST", 4, 1, 15, 0, None, BARN_HUB),
    ]


def circuit_patch(circuit_id: str, body: dict) -> tuple:
    return ("PATCH", f"/api/ResidentialBreakers/{circuit_id}", body)


# --- the tested shape ------------------------------------------------------------------


async def test_switching_off_the_tested_shape_is_reported_by_the_panel(cloud, client):
    result = await data(client, "switch_off_circuit", circuit="sauna")
    assert cloud.circuit_patches() == [(SAUNA, OFF)]
    assert result["command"] == "switch_off_circuit"
    assert result["circuit"] == {"name": "Sauna", "panel": "House Panel", "position": 9,
                                 "poles": 2}  # fmt: skip
    assert result["outcome"] == "reported" and "reason" not in result
    assert result["before"] == {"state": "on", "handle": "on", "remote": "on"}
    assert result["after"] == {"state": "remotely_off", "handle": "on", "remote": "off"}
    assert "untested" not in result
    # The fresh read, the PATCH, then the panel's own list until it reports (the second).
    after_patch = cloud.timeline[cloud.timeline.index(circuit_patch(SAUNA, OFF)) + 1 :]
    assert after_patch == [HOUSE_LIST, HOUSE_LIST]


# The texts, written out from the spec rather than taken from the code.
STATE_NOTE = (
    "state on: the handle is on and, for a circuit that can be switched remotely, so is its "
    "remote switch. remotely_off: switched off remotely; its handle at the panel still shows "
    "on, so it looks on at the panel, and it must not be treated as safe to work on. "
    "off_at_panel: its handle is off; it can only be switched on at the panel. tripped: it "
    "switched itself off (see trip_cause); it can only be reset at the panel. not_reporting "
    "and unknown: the panel does not report a usable state. All of this is as the panel last "
    "reported it to the cloud."
)
REPORTED_WARNING = (
    "Switch-off warning: the panel reports that it switched off the circuit {name} ({panel}), "
    "so power to everything on that circuit was cut. Its handle at the panel still shows on: "
    "a circuit switched off this way must not be treated as safe to work on. Tell the owner."
)
SENT_WARNING = (
    "Switch-off warning: a request to switch off the circuit {name} ({panel}) was sent, so "
    "power to everything on that circuit may have been cut. A circuit switched off this way "
    "still shows on at its handle in the panel and must not be treated as safe to work on. "
    "Tell the owner."
)
UNTESTED_NOTE = (
    "Switching circuits was tested live once, on one two-pole circuit that was drawing "
    "nothing. This circuit differs (see untested), so the panel's behaviour in this case has "
    "not been observed. The outcome still says only what the panel reported."
)


def reported_note(direction: str) -> str:
    return (
        f"reported means the cloud accepted the request and the panel then reported the "
        f"circuit {direction} (see after). That is the panel's own report, not only the "
        f"cloud's record of the request. Do not resend on your own."
    )


def reported_with_reason_note(direction: str) -> str:
    return (
        f"The cloud did not answer the request properly (see reason), but the panel then "
        f"reported the circuit {direction} (see after). Do not resend on your own."
    )


def not_reported_note(direction: str, seconds: str) -> str:
    return (
        f"The cloud accepted the request, but the panel had not reported the circuit "
        f"{direction} when the server stopped watching, {seconds} seconds later (see after). "
        f"Whether the panel will act is not known. Do not resend on your own: tell the owner, "
        f"and check the circuit with list_panels in a minute."
    )


REPORTED_OTHER_NOTE = (
    "The cloud accepted the request, but the panel then reported a state other than the one "
    "requested (see after). Tell the owner: the circuit may need to be checked at the panel "
    "or in the brand's app. Do not resend on your own."
)
WATCH_FAILED_NOTE = (
    "The cloud accepted the request, but the server could not read the circuit's state "
    "afterwards, so whether the panel acted is not known. Read it with list_panels before "
    "doing anything else, and tell the owner. Do not resend on your own."
)


def unknown_note(direction: str) -> str:
    return (
        f"A request was sent, but the cloud did not answer it (no_answer_from_cloud), answered "
        f"with an error of its own (cloud_error) or gave an answer this server does not "
        f"understand (answer_not_understood), and the panel had not reported the circuit "
        f"{direction} when the server stopped watching (see after, if present). Whether it "
        f"was applied is not known. Read the circuit with list_panels before sending anything "
        f"else, and tell the owner. Do not resend on your own."
    )


FAILED_NOTE = (
    "The cloud refused the request (see reason and http_status). Tell the owner. Do not "
    "resend on your own."
)
NOT_SENT_NOTES = {
    "panel_offline": "The cloud shows this circuit's panel offline, so nothing was sent. "
    "Switching a circuit while its panel is offline has not been tested.",
    "locked": "The cloud marks this circuit as locked. What that means has not been checked, "
    "so this server does not switch it, and nothing was sent. The owner can use the brand's "
    "app.",
    ("tripped", "on"): "This circuit has tripped (see before). It cannot be switched on "
    "remotely: it has to be reset at the panel, by a person, after the cause has been dealt "
    "with. Nothing was sent.",
    ("tripped", "off"): "This circuit has tripped (see before), so it is already off, and "
    "nothing was sent. It has to be reset at the panel.",
    ("off_at_panel", "on"): "This circuit is off at its handle in the panel. It cannot be "
    "switched on remotely: someone has to switch it on at the panel. Nothing was sent.",
    ("off_at_panel", "off"): "This circuit is already off at its handle in the panel, so "
    "nothing was sent.",
    "not_reporting": "The panel reports that it is not in contact with this circuit, so its "
    "state is not known and nothing was sent.",
    "state_unknown": "This circuit's state is one this server does not understand, so nothing "
    "was sent. The owner can check it in the brand's app.",
    "remote_switch_busy": "The panel reports this circuit's remote switch as still changing "
    "(see before), so nothing was sent. Check it again with list_panels in a minute.",
    "remote_switch_fault": "The panel reports a problem with this circuit's remote switch (see "
    "before), so nothing was sent. The owner should check the circuit at the panel or in the "
    "brand's app.",
    "remote_state_unknown": "The panel does not report whether this circuit is remotely on or "
    "off, so nothing was sent.",
    "already_off": "The panel already reports this circuit remotely off, so nothing was sent. "
    "Its handle still shows on: it must not be treated as safe to work on.",
    "already_on": "The panel already reports this circuit on, so nothing was sent.",
    "sign_in_failed": "The server could not sign in to send the request, so nothing was sent.",
    "could_not_connect": "The server could not connect to the cloud, so the request was not "
    "sent and changed nothing. The home's or the server's internet connection may be down: "
    "tell the owner.",
    "not_sendable": "The server could not send the request (see the server log), so nothing "
    "was sent.",
}
TOOLS = {"off": "switch_off_circuit", "on": "switch_on_circuit"}
WORDS = {"off": "remotely off", "on": "on"}
ON_STATE = {"state": "on", "handle": "on", "remote": "on"}
OFF_STATE = {"state": "remotely_off", "handle": "on", "remote": "off"}
EXPIRED = NOW + timedelta(days=60)  # past the cached token's life
LAST_FRESH_READ = ("GET", f"/api/IotWhems/{BARN_HUB}/iotCts")


def remotely_off(cloud, circuit_id: str) -> None:
    cloud.circuit(circuit_id)["remoteState"] = "RemoteOFF"


def at_patch(cloud, action) -> None:
    """Run *action* once, when the circuit PATCH is received (before it is answered)."""
    done = []

    def hook(item):
        if not done and item[0] == "PATCH" and "/ResidentialBreakers/" in item[1]:
            done.append(True)
            action()

    cloud.timeline.hooks.append(hook)


def watch_reads(cloud) -> list:
    """The requests after the circuit PATCH."""
    patches = [i for i, item in enumerate(cloud.timeline) if item[0] == "PATCH"]
    return list(cloud.timeline[patches[-1] + 1 :]) if patches else []


def sent_nothing(cloud) -> bool:
    return not [s for s in cloud.sent if s.method != "GET"]


async def test_the_whole_result_of_a_reported_switch_off(cloud, client):
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert set(result) == {"command", "circuit", "outcome", "before", "after", "watched_seconds",
                           "note", "switch_off_warning", "state_note"}  # fmt: skip
    assert result["note"] == reported_note("remotely off")
    assert result["switch_off_warning"] == REPORTED_WARNING.format(name="Sauna",
                                                                   panel="House Panel")  # fmt: skip
    assert result["state_note"] == STATE_NOTE
    assert 0.05 <= result["watched_seconds"] <= 0.6
    assert result["watched_seconds"] == round(result["watched_seconds"], 1)
    assert cloud.circuit(SAUNA)["remoteState"] == "RemoteOFF"


async def test_switching_on_a_remotely_off_circuit_is_reported_without_a_warning(cloud, client):
    remotely_off(cloud, SAUNA)
    result = await data(client, "switch_on_circuit", circuit="Sauna")
    assert cloud.circuit_patches() == [(SAUNA, ON)]
    assert (result["outcome"], result["before"], result["after"]) == (
        "reported", OFF_STATE, ON_STATE)  # fmt: skip
    assert result["note"] == reported_note("on")
    assert "switch_off_warning" not in result and "untested" not in result


async def test_the_watch_reads_once_a_second_scaled_and_stops_at_the_report(cloud, client):
    cloud.panel_reports[SAUNA] = PanelReport(after=4)
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert result["outcome"] == "reported"
    assert watch_reads(cloud) == [HOUSE_LIST] * 4  # only its own panel, none after the report
    times = [s.at for s in cloud.sent if s.method == "PATCH" or s.path == HOUSE_LIST[1]][-5:]
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
    assert all(gap >= 0.045 for gap in gaps), gaps  # first read 0.05 s after, then every 0.05 s


@pytest.mark.parametrize("after", [1, 3])
async def test_a_report_on_the_first_or_a_later_read(cloud, client, after):
    cloud.panel_reports[SAUNA] = PanelReport(after=after)
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert (result["outcome"], result["after"]) == ("reported", OFF_STATE)
    assert len(watch_reads(cloud)) == after


async def test_a_report_after_the_remote_switch_shows_pending(cloud, client):
    remotely_off(cloud, SAUNA)
    cloud.panel_reports[SAUNA] = PanelReport(after=3, pending=True)
    result = await data(client, "switch_on_circuit", circuit="Sauna")
    assert (result["outcome"], result["after"]) == ("reported", ON_STATE)
    assert len(watch_reads(cloud)) == 3


async def test_a_panel_that_never_reports_is_accepted_but_not_reported(cloud, client):
    cloud.panel_reports[SAUNA] = PanelReport(never=True)
    started = asyncio.get_running_loop().time()
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert asyncio.get_running_loop().time() - started < 2.0
    assert (result["outcome"], result["reason"]) == ("accepted", "not_reported")
    assert result["after"] == ON_STATE  # the old state, as last read
    assert result["note"] == not_reported_note("remotely off", "0.6")
    assert result["switch_off_warning"] == SENT_WARNING.format(name="Sauna", panel="House Panel")
    assert 0.5 <= result["watched_seconds"] <= 0.8
    assert cloud.circuit_patches() == [(SAUNA, OFF)]  # never resent


@pytest.mark.parametrize(
    ("report", "after"),
    [
        (PanelReport(remote="RemoteFAILEDOFF"), {"state": "unknown", "handle": "on",
                                                 "remote": "failed_off"}),
        (PanelReport(remote="RemoteERROR"), {"state": "unknown", "handle": "on",
                                             "remote": "error"}),
        (PanelReport(remote="RemoteOVERVOLTAGEOFF"), {"state": "unknown", "handle": "on",
                                                      "remote": "overvoltage"}),
        (PanelReport(handle="OverloadTrip"), {"state": "tripped", "handle": "tripped",
                                              "remote": "on", "trip_cause": "overload"}),
        (PanelReport(handle="ManualOFF"), {"state": "off_at_panel", "handle": "off",
                                           "remote": "on"}),
        (PanelReport(handle="NotCommunicating"), {"state": "not_reporting",
                                                  "handle": "not_reporting", "remote": "on"}),
    ],
)  # fmt: skip
async def test_another_state_reported_by_the_panel(cloud, client, report, after):
    cloud.panel_reports[SAUNA] = report
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert (result["outcome"], result["reason"], result["after"]) == (
        "accepted", "reported_other", after)  # fmt: skip
    assert result["note"] == REPORTED_OTHER_NOTE
    assert len(watch_reads(cloud)) == 2  # it stops at the report
    assert result["switch_off_warning"] == SENT_WARNING.format(name="Sauna", panel="House Panel")


async def test_an_unrecognised_value_keeps_the_watch_going_and_is_never_reported(cloud, client):
    remotely_off(cloud, SAUNA)
    cloud.panel_reports[SAUNA] = PanelReport(after=1, remote="RemoteSOMETHINGNEW")
    result = await data(client, "switch_on_circuit", circuit="Sauna")
    assert (result["outcome"], result["reason"]) == ("accepted", "not_reported")
    assert result["after"] == {"state": "unknown", "handle": "on", "remote": "unknown"}
    assert len(watch_reads(cloud)) > 3
    assert result["note"] == not_reported_note("on", "0.6")


async def test_every_watch_read_failing_is_a_failed_watch(cloud, client):
    at_patch(cloud, lambda: cloud.get_replies.__setitem__(HOUSE_LIST[1], [503] * 100))
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert (result["outcome"], result["reason"]) == ("accepted", "watch_failed")
    assert "after" not in result and result["watched_seconds"] >= 0.5
    assert result["note"] == WATCH_FAILED_NOTE
    assert len(watch_reads(cloud)) > 2  # unusable reads: the watch goes on


async def test_a_circuit_missing_from_every_read_is_a_failed_watch(cloud, client):
    cloud.panel_reports[SAUNA] = PanelReport(missing=True)
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert (result["outcome"], result["reason"]) == ("accepted", "watch_failed")
    assert "after" not in result
    assert len(watch_reads(cloud)) > 2


async def test_a_rate_limit_during_the_watch_ends_it_at_once(cloud, client):
    at_patch(cloud, lambda: cloud.get_replies.__setitem__(HOUSE_LIST[1], [429]))
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert (result["outcome"], result["reason"]) == ("accepted", "watch_failed")
    assert watch_reads(cloud) == [HOUSE_LIST]


async def test_a_rejected_token_during_the_watch_ends_it_at_once(cloud, client):
    def reject():
        cloud.refuse_token_for = {HOUSE_HUB}
        cloud.login_replies = [(200, login_response(FRESH_TOKEN))]

    at_patch(cloud, reject)
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert (result["outcome"], result["reason"]) == ("accepted", "watch_failed")
    # One read, rejected; a sign-in; the same read again, rejected: then nothing more.
    assert [item[0] for item in watch_reads(cloud)] == ["GET", "POST", "GET"]


@pytest.mark.parametrize(
    ("reply", "reason", "status"),
    [(LOST, "no_answer_from_cloud", None), (AppliedThen(502), "cloud_error", 502),
     (AppliedThen(302), "answer_not_understood", 302)],
)  # fmt: skip
async def test_a_request_without_a_proper_answer_is_reported_when_the_panel_reports(
    cloud, client, reply, reason, status
):
    cloud.circuit_patch_replies[SAUNA] = [reply]
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert (result["outcome"], result["reason"], result.get("http_status")) == (
        "reported", reason, status)  # fmt: skip
    assert result["after"] == OFF_STATE
    assert result["note"] == reported_with_reason_note("remotely off")
    assert result["switch_off_warning"] == REPORTED_WARNING.format(name="Sauna",
                                                                   panel="House Panel")  # fmt: skip
    assert cloud.circuit_patches() == [(SAUNA, OFF)]


@pytest.mark.parametrize(
    ("reply", "reason", "status"),
    [(HANG, "no_answer_from_cloud", None), (502, "cloud_error", 502),
     (302, "answer_not_understood", 302)],
)  # fmt: skip
async def test_a_request_without_a_proper_answer_is_unknown_and_still_watched(
    cloud, client, reply, reason, status
):
    remotely_off(cloud, SAUNA)
    cloud.circuit_patch_replies[SAUNA] = [reply]
    started = asyncio.get_running_loop().time()
    result = await data(client, "switch_on_circuit", circuit="Sauna")
    assert asyncio.get_running_loop().time() - started < 2.5  # a hang is cut off at 1 s
    assert (result["outcome"], result["reason"], result.get("http_status")) == (
        "unknown", reason, status)  # fmt: skip
    assert result["after"] == OFF_STATE  # watched: the panel showed no change
    assert result["watched_seconds"] >= 0.5
    assert result["note"] == unknown_note("on")
    assert cloud.circuit_patches() == [(SAUNA, ON)]  # never resent


async def test_an_unknown_switch_off_carries_the_sent_warning(cloud, client):
    cloud.circuit_patch_replies[SAUNA] = [503]
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert result["outcome"] == "unknown"
    assert result["switch_off_warning"] == SENT_WARNING.format(name="Sauna", panel="House Panel")


@pytest.mark.parametrize(
    ("status", "reason"), [(400, "cloud_refused"), (404, "cloud_refused"),
                           (401, "sign_in_rejected"), (429, "rate_limited")],
)  # fmt: skip
async def test_a_refusal_is_failed_and_not_watched(cloud, settings, client, status, reason):
    cloud.circuit_patch_replies[SAUNA] = [status]
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert (result["outcome"], result["reason"], result["http_status"]) == (
        "failed", reason, status)  # fmt: skip
    assert result["note"] == FAILED_NOTE
    assert "after" not in result and "watched_seconds" not in result
    assert watch_reads(cloud) == []
    assert cloud.circuit_patches() == [(SAUNA, OFF)]
    assert cloud.logins() == [] and settings.token_path.exists()  # a 401 signs in nowhere
    assert result["switch_off_warning"] == SENT_WARNING.format(name="Sauna", panel="House Panel")


def expire_token_after_the_fresh_read(cloud, clock, *login_replies) -> None:
    def hook(item):
        if item == LAST_FRESH_READ and clock.now != EXPIRED:
            clock.now = EXPIRED
            cloud.login_replies = list(login_replies)

    cloud.timeline.hooks.append(hook)


async def test_a_failed_sign_in_before_the_request_means_it_was_not_sent(cloud, clock, client):
    expire_token_after_the_fresh_read(cloud, clock, httpx2.ReadTimeout)
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert (result["outcome"], result["reason"]) == ("not_sent", "sign_in_failed")
    assert result["note"] == NOT_SENT_NOTES["sign_in_failed"]
    assert cloud.circuit_patches() == [] and len(cloud.logins()) == 1
    assert "switch_off_warning" not in result and "watched_seconds" not in result


@pytest.mark.parametrize("failure", [httpx2.ConnectError, httpx2.ConnectTimeout, CONNECT_HANG])
async def test_a_request_that_could_not_connect_was_not_sent(cloud, client, failure):
    cloud.circuit_patch_replies[SAUNA] = [failure]
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert (result["outcome"], result["reason"]) == ("not_sent", "could_not_connect")
    assert result["note"] == NOT_SENT_NOTES["could_not_connect"]
    assert "switch_off_warning" not in result and watch_reads(cloud) == []
    assert cloud.circuit(SAUNA)["remoteState"] == "RemoteON"


async def test_a_request_the_servers_own_guard_refuses_is_not_sent(cloud, client, monkeypatch):
    monkeypatch.setattr(client_module, "CIRCUIT_FIELDS", frozenset({"remoteOn"}))
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert (result["outcome"], result["reason"]) == ("not_sent", "not_sendable")
    assert result["note"] == NOT_SENT_NOTES["not_sendable"]
    assert cloud.circuit_patches() == [] and sent_nothing(cloud)
    assert "switch_off_warning" not in result


# --- which circuits can be switched ----------------------------------------------------


@pytest.mark.parametrize("direction", ["off", "on"])
@pytest.mark.parametrize(
    ("circuit", "change", "reason", "before"),
    [
        ("Workshop", None, "tripped",
         {"state": "tripped", "handle": "tripped", "remote": "on", "trip_cause": "overload"}),
        ("Kiln", None, "off_at_panel", {"state": "off_at_panel", "handle": "off", "remote": "on"}),
        ("Pool Pump", None, "locked", ON_STATE),
        ("Sauna", {"currentState": "NotCommunicating"}, "not_reporting",
         {"state": "not_reporting", "handle": "not_reporting", "remote": "on"}),
        ("Sauna", {"currentState": "undefined"}, "state_unknown",
         {"state": "unknown", "handle": "unknown", "remote": "on"}),
        ("Sauna", {"currentState": "ManualMAYBE"}, "state_unknown",
         {"state": "unknown", "handle": "unknown", "remote": "on"}),
        ("Sauna", {"currentState": None}, "state_unknown",
         {"state": "unknown", "handle": "unknown", "remote": "on"}),
        ("Sauna", {"remoteState": "RemotePENDINGON"}, "remote_switch_busy",
         {"state": "unknown", "handle": "on", "remote": "pending_on"}),
        ("Sauna", {"remoteState": "RemotePENDINGOFF"}, "remote_switch_busy",
         {"state": "unknown", "handle": "on", "remote": "pending_off"}),
        ("Sauna", {"remoteState": "RemoteFAILEDON"}, "remote_switch_fault",
         {"state": "unknown", "handle": "on", "remote": "failed_on"}),
        ("Sauna", {"remoteState": "RemoteFAILEDOFF"}, "remote_switch_fault",
         {"state": "unknown", "handle": "on", "remote": "failed_off"}),
        ("Sauna", {"remoteState": "RemoteERROR"}, "remote_switch_fault",
         {"state": "unknown", "handle": "on", "remote": "error"}),
        ("Sauna", {"remoteState": "RemoteOVERVOLTAGE"}, "remote_switch_fault",
         {"state": "unknown", "handle": "on", "remote": "overvoltage"}),
        ("Sauna", {"remoteState": "RemoteOVERVOLTAGEON"}, "remote_switch_fault",
         {"state": "unknown", "handle": "on", "remote": "overvoltage"}),
        ("Sauna", {"remoteState": "UNKNOWN"}, "remote_state_unknown",
         {"state": "unknown", "handle": "on", "remote": "unknown"}),
        ("Sauna", {"remoteState": None}, "remote_state_unknown",
         {"state": "unknown", "handle": "on", "remote": "unknown"}),
        ("Sauna", {"remoteState": "remoteon"}, "remote_state_unknown",  # compared exactly
         {"state": "unknown", "handle": "on", "remote": "unknown"}),
    ],
)  # fmt: skip
async def test_a_circuit_whose_state_cannot_be_switched_gets_nothing_sent(
    cloud, client, direction, circuit, change, reason, before
):
    if change:
        cloud.breakers[HOUSE_HUB][[b["name"] for b in cloud.breakers[HOUSE_HUB]].index(
            circuit)].update(change)  # fmt: skip
    result = await data(client, TOOLS[direction], circuit=circuit)
    assert (result["outcome"], result["reason"]) == ("not_sent", reason)
    assert result["before"] == before
    note = NOT_SENT_NOTES.get((reason, direction)) or NOT_SENT_NOTES[reason]
    assert result["note"] == note
    assert set(result) == {"command", "circuit", "outcome", "reason", "before", "note",
                           "state_note"}  # fmt: skip
    assert sent_nothing(cloud)


@pytest.mark.parametrize(("direction", "reason"), [("off", "already_off"), ("on", "already_on")])
async def test_a_circuit_already_in_the_asked_state_gets_nothing_sent(
    cloud, client, direction, reason
):
    if direction == "off":
        remotely_off(cloud, SAUNA)
    result = await data(client, TOOLS[direction], circuit="Sauna")
    assert (result["outcome"], result["reason"]) == ("not_sent", reason)
    assert result["before"] == (OFF_STATE if direction == "off" else ON_STATE)
    assert result["note"] == NOT_SENT_NOTES[reason]
    assert "switch_off_warning" not in result
    assert sent_nothing(cloud)


@pytest.mark.parametrize("direction", ["off", "on"])
async def test_an_offline_panel_comes_first(cloud, client, direction):
    cloud.hubs[0]["connected"] = False
    result = await data(client, TOOLS[direction], circuit="Workshop")  # tripped too
    assert (result["outcome"], result["reason"]) == ("not_sent", "panel_offline")
    assert result["note"] == NOT_SENT_NOTES["panel_offline"]
    assert sent_nothing(cloud)


async def test_a_locked_circuit_comes_before_its_handle(cloud, client):
    cloud.circuit(POOL_PUMP)["currentState"] = "ManualOFF"
    result = await data(client, "switch_on_circuit", circuit="Pool Pump")
    assert result["reason"] == "locked"


@pytest.mark.parametrize("tool", TOOLS.values())
async def test_a_circuit_that_is_not_metered_is_an_error(cloud, client, tool):
    text = await error(client, tool, circuit="dryer")
    assert text == (
        "[NOT_METERED] Circuit 'Dryer' is not metered, so it cannot be switched remotely."
    )
    assert sent_nothing(cloud)


@pytest.mark.parametrize("tool", TOOLS.values())
async def test_a_metered_circuit_not_offered_for_switching_is_an_error(cloud, client, tool):
    cloud.hubs[0]["connected"] = False  # an error comes before any state check
    text = await error(client, tool, circuit="Workshop Outlets")
    assert text == (
        "[UNSUPPORTED] Circuit 'Workshop Outlets' is metered, but the panel does not offer "
        "switching it remotely."
    )
    assert sent_nothing(cloud)


async def test_a_remote_capable_mark_must_be_the_boolean_true(cloud, client):
    cloud.circuit(SAUNA)["canRemoteOn"] = "true"
    assert code_of(await error(client, "switch_off_circuit", circuit="Sauna")) == "UNSUPPORTED"


async def test_a_circuit_whose_id_is_not_letters_and_digits_is_never_sent(cloud, client):
    cloud.circuit(SAUNA)["id"] = "b-30"
    text = await error(client, "switch_off_circuit", circuit="Sauna")
    assert code_of(text) == "INTERNAL"
    assert sent_nothing(cloud)


# --- names -----------------------------------------------------------------------------


async def test_a_wrong_name_lists_only_the_metered_circuits(cloud, client):
    text = await error(client, "switch_off_circuit", circuit="Oven")
    assert text == (
        "[UNKNOWN_CIRCUIT] No circuit is named 'Oven'. The metered circuits are: Heat Pump, "
        "Kiln, Lights, Pool Pump, Sauna, Water Heater, Well Pump, Workshop, Workshop Outlets. "
        "list_panels shows every circuit and which can be switched."
    )
    text = await error(client, "switch_on_circuit", circuit="Sauna", panel="barn panel")
    assert text == (
        "[UNKNOWN_CIRCUIT] No circuit in Barn Panel is named 'Sauna'. The metered circuits "
        "there are: Lights, Well Pump. list_panels shows every circuit and which can be "
        "switched."
    )
    assert sent_nothing(cloud)


async def test_a_wrong_panel_lists_the_panels(cloud, client):
    text = await error(client, "switch_off_circuit", circuit="Sauna", panel="Annex Panel")
    assert text == (
        "[UNKNOWN_PANEL] No panel is named 'Annex Panel'. The panels are: Barn Panel, House Panel."
    )


async def test_a_name_in_two_panels_needs_the_panel(cloud, client):
    text = await error(client, "switch_off_circuit", circuit="lights")
    assert text == (
        "[AMBIGUOUS_NAME] A circuit named 'lights' is in more than one panel: House Panel, "
        "Barn Panel. Name the panel too."
    )
    assert sent_nothing(cloud)
    result = await data(client, "switch_off_circuit", circuit="lights", panel="BARN PANEL")
    assert result["circuit"] == {"name": "Lights", "panel": "Barn Panel", "position": 4,
                                 "poles": 1}  # fmt: skip
    assert result["outcome"] == "reported"
    assert cloud.circuit_patches() == [(BARN_LIGHTS, OFF)]
    assert watch_reads(cloud) == [BARN_LIST, BARN_LIST]  # only its own panel's list


async def test_two_circuits_with_one_name_in_one_panel(cloud, client):
    cloud.breakers[HOUSE_HUB].append(
        breaker("b37", "Sauna", "LB120-DST", 23, 1, 20, 0, None, HOUSE_HUB)
    )
    text = await error(client, "switch_off_circuit", circuit="Sauna")
    assert text == (
        "[AMBIGUOUS_NAME] More than one circuit in House Panel is named 'Sauna'. Rename one in "
        "the brand's app."
    )
    assert sent_nothing(cloud)


@pytest.mark.parametrize(
    ("arguments", "message"),
    [({"circuit": ""}, "Name one circuit, by its name from list_panels."),
     ({"circuit": "  "}, "Name one circuit, by its name from list_panels."),
     ({"circuit": "Sauna", "panel": " "}, "The panel name is empty.")],
)  # fmt: skip
async def test_a_blank_name_is_invalid_and_nothing_is_read(cloud, client, arguments, message):
    for tool in TOOLS.values():
        assert await error(client, tool, **arguments) == f"[INVALID_ARGUMENT] {message}"
    assert cloud.sent == []


async def test_a_home_without_panels_has_no_data(cloud, client):
    cloud.hubs = []
    assert code_of(await error(client, "switch_off_circuit", circuit="Sauna")) == "NO_DATA"


# --- the untested cases ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("circuit", "change", "direction", "untested"),
    [
        ("Water Heater", {}, "off", ["single_pole", "drawing_power"]),
        ("Water Heater", {"remoteState": "RemoteOFF"}, "on", ["single_pole"]),
        ("Heat Pump", {}, "off", ["drawing_power"]),
        ("Sauna", {"power": None, "power2": None}, "off", ["no_draw_reading"]),
        ("Sauna", {"poles": None}, "off", ["poles_unknown"]),
        ("Sauna", {"poles": 3, "remoteState": "RemoteOFF"}, "on", ["poles_unknown"]),
        ("Sauna", {"power": 900, "remoteState": "RemoteOFF"}, "on", None),  # load: off only
    ],
)  # fmt: skip
async def test_a_circuit_unlike_the_tested_one_is_switched_and_flagged(
    cloud, client, circuit, change, direction, untested
):
    record = next(b for b in cloud.breakers[HOUSE_HUB] if b["name"] == circuit)
    record.update(change)
    result = await data(client, TOOLS[direction], circuit=circuit)
    assert result["outcome"] == "reported"
    assert result.get("untested") == untested
    assert result.get("untested_note") == (UNTESTED_NOTE if untested else None)


async def test_nothing_sent_is_never_flagged_untested(cloud, client):
    cloud.circuit(WATER_HEATER)["remoteState"] = "RemotePENDINGOFF"
    result = await data(client, "switch_off_circuit", circuit="Water Heater")
    assert result["outcome"] == "not_sent"
    assert "untested" not in result and "untested_note" not in result


# --- list_panels ------------------------------------------------------------------------


def listed(result: dict, panel: str, name: str) -> dict:
    (found,) = [c for p in result["panels"] if p["name"] == panel for c in p["circuits"]
                if c["name"] == name]  # fmt: skip
    return found


async def test_list_panels_shows_each_metered_circuits_state_and_what_can_be_switched(
    cloud, client
):
    remotely_off(cloud, WATER_HEATER)
    cloud.circuit(WELL_PUMP)["currentState"] = "ShortCircuitTrip"
    result = await data(client, "list_panels")
    assert listed(result, "House Panel", "Sauna") == {
        "name": "Sauna", "position": 9, "poles": 2, "rated_amps": 50, "metered": True,
        "state": "on", "handle": "on", "remote": "on", "can_switch": "off"}  # fmt: skip
    water_heater = listed(result, "House Panel", "Water Heater")
    assert {k: water_heater[k] for k in ("state", "handle", "remote", "can_switch")} == {
        "state": "remotely_off", "handle": "on", "remote": "off", "can_switch": "on"}  # fmt: skip
    assert listed(result, "House Panel", "Workshop Outlets") == {
        "name": "Workshop Outlets", "position": 11, "poles": 1, "rated_amps": 20,
        "metered": True, "state": "on", "handle": "on", "can_switch": None,
        "cannot_switch_reason": "not_remote_capable"}  # fmt: skip
    workshop = listed(result, "House Panel", "Workshop")
    assert {k: workshop.get(k) for k in ("state", "handle", "trip_cause", "can_switch",
                                         "cannot_switch_reason")} == {
        "state": "tripped", "handle": "tripped", "trip_cause": "overload", "can_switch": None,
        "cannot_switch_reason": "tripped"}  # fmt: skip
    assert listed(result, "Barn Panel", "Well Pump")["trip_cause"] == "short_circuit"
    kiln = listed(result, "House Panel", "Kiln")
    assert (kiln["state"], kiln["cannot_switch_reason"]) == ("off_at_panel", "off_at_panel")
    assert listed(result, "House Panel", "Pool Pump")["cannot_switch_reason"] == "locked"
    assert listed(result, "House Panel", "Dryer") == {  # not metered: unchanged
        "name": "Dryer",
        "position": 5,
        "poles": 2,
        "rated_amps": 30,
        "metered": False,
    }
    assert result["state_note"] == STATE_NOTE
    assert "not metered have no figures" in result["note"]


@pytest.mark.parametrize(
    ("change", "state", "trip_cause", "reason"),
    [
        ({"currentState": "GFCIFault"}, "tripped", "ground_fault", "tripped"),
        ({"currentState": "SoftwareTrip"}, "tripped", "other", "tripped"),
        ({"currentState": "NotCommunicating"}, "not_reporting", None, "not_reporting"),
        ({"currentState": "UNDEFINED"}, "unknown", None, "state_unknown"),
        ({"remoteState": "RemotePENDINGOFF"}, "unknown", None, "remote_switch_busy"),
        ({"remoteState": "RemoteOVERVOLTAGEOFF"}, "unknown", None, "remote_switch_fault"),
        ({"remoteState": "UNKNOWN"}, "unknown", None, "remote_state_unknown"),
        ({"locked": True, "currentState": "OverloadTrip"}, "tripped", "overload", "locked"),
    ],
)  # fmt: skip
async def test_list_panels_gives_the_first_reason_a_circuit_cannot_be_switched(
    cloud, client, change, state, trip_cause, reason
):
    cloud.circuit(SAUNA).update(change)
    sauna = listed(await data(client, "list_panels"), "House Panel", "Sauna")
    assert (sauna["state"], sauna.get("trip_cause"), sauna["can_switch"]) == (
        state, trip_cause, None)  # fmt: skip
    assert sauna["cannot_switch_reason"] == reason


async def test_list_panels_on_an_offline_panel(cloud, client):
    cloud.hubs[1]["connected"] = False
    result = await data(client, "list_panels")
    assert listed(result, "Barn Panel", "Lights")["cannot_switch_reason"] == "panel_offline"
    assert listed(result, "Barn Panel", "Lights")["state"] == "on"  # as last reported
    assert listed(result, "House Panel", "Lights")["can_switch"] == "off"


async def test_what_list_panels_says_can_be_switched_is_what_a_tool_would_send(cloud, client):
    for circuit_id, change in ((KILN, {}), (SAUNA, {"remoteState": "RemoteOFF"})):
        cloud.circuit(circuit_id).update(change)
    result = await data(client, "list_panels")
    for name, panel in (("Sauna", "House Panel"), ("Kiln", "House Panel"),
                        ("Well Pump", "Barn Panel")):  # fmt: skip
        circuit = listed(result, panel, name)
        for direction, tool in TOOLS.items():
            outcome = await data(client, tool, circuit=name, panel=panel)
            sent = outcome["outcome"] != "not_sent"
            assert sent == (circuit["can_switch"] == direction), (name, direction)
            if sent:
                result = await data(client, "list_panels")
                break


# --- the cap and the lock --------------------------------------------------------------


async def test_device_and_circuit_commands_share_the_cap(cloud, clock, client):
    for index in range(15):
        await data(client, "turn_off", kind="light")
        tool = "switch_off_circuit" if index % 2 == 0 else "switch_on_circuit"
        assert (await data(client, tool, circuit="Sauna"))["outcome"] == "reported"
    text = await error(client, "switch_on_circuit", circuit="Sauna")
    assert code_of(text) == "COMMAND_LIMIT"
    assert code_of(await error(client, "turn_on", device="Study Lamp")) == "COMMAND_LIMIT"
    assert len(cloud.circuit_patches()) == 15
    clock.now = NOW + timedelta(seconds=60)
    assert (await data(client, "switch_on_circuit", circuit="Sauna"))["outcome"] == "reported"


async def test_a_circuit_command_counts_only_when_sent(cloud, clock, client):
    for _ in range(12):
        await data(client, "switch_off_circuit", circuit="Kiln")  # not_sent
        await error(client, "switch_off_circuit", circuit="Dryer")  # NOT_METERED
        await error(client, "switch_off_circuit", circuit="Nowhere")  # UNKNOWN_CIRCUIT
    expire_token_after_the_fresh_read(cloud, clock, httpx2.ReadTimeout)
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert result["reason"] == "sign_in_failed"  # stopped before it was counted
    cloud.timeline.hooks.clear()
    clock.now = NOW
    for _ in range(30):
        await data(client, "turn_off", device="Study Lamp")
    assert code_of(await error(client, "turn_off", device="Study Lamp")) == "COMMAND_LIMIT"
    assert cloud.circuit_patches() == []


async def test_a_device_command_waits_for_a_circuit_watch_to_end(cloud, client):
    cloud.panel_reports[SAUNA] = PanelReport(never=True)
    circuit = asyncio.create_task(data(client, "switch_off_circuit", circuit="Sauna"))
    await asyncio.wait_for(cloud.timeline.reached(circuit_patch(SAUNA, OFF)), 2)
    device = asyncio.create_task(data(client, "turn_off", device="Study Lamp"))
    result, _ = await asyncio.gather(circuit, device)
    assert result["reason"] == "not_reported"
    steps = list(cloud.timeline)
    first_device_step = steps.index(("GET", "/api/Residences/4101/iotSwitches"))
    last_watch_read = max(i for i, step in enumerate(steps) if step == HOUSE_LIST)
    assert last_watch_read < first_device_step  # the device command ran only afterwards


async def test_a_cancelled_circuit_command_frees_the_lock_and_is_never_resent(cloud, make_server):
    cloud.circuit_patch_replies[SAUNA] = [HANG]
    async with Client(make_server(timings=Timings())) as client:
        task = asyncio.create_task(call(client, "switch_off_circuit", circuit="Sauna"))
        await asyncio.wait_for(cloud.timeline.reached(circuit_patch(SAUNA, OFF)), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        result = await asyncio.wait_for(data(client, "turn_on", device="Den Fan"), 2)
    assert result["devices"][0]["outcome"] == "accepted"
    assert cloud.circuit_patches() == [(SAUNA, OFF)]
    after = cloud.timeline[cloud.timeline.index(circuit_patch(SAUNA, OFF)) + 1 :]
    assert HOUSE_LIST not in after  # the watch ended with the call
    assert after[-1] == ("PATCH", "/api/IotSwitches/202", {"power": "ON"})


# --- every outcome: requests, wording, logs ----------------------------------------------


async def run_every_circuit_outcome(cloud, clock, client, monkeypatch) -> list[dict]:
    """One call for each circuit outcome and reason, in both directions."""
    results = []

    async def run(tool, **arguments):
        results.append(await data(client, tool, **arguments))

    await run("switch_off_circuit", circuit="Sauna")  # reported
    await run("switch_off_circuit", circuit="Sauna")  # already_off
    await run("switch_on_circuit", circuit="Sauna")  # reported
    await run("switch_on_circuit", circuit="Sauna")  # already_on
    cloud.panel_reports[SAUNA] = PanelReport(never=True)
    await run("switch_off_circuit", circuit="Sauna")  # not_reported
    remotely_off(cloud, SAUNA)
    cloud.panel_reports[SAUNA] = PanelReport(remote="RemoteFAILEDON")
    await run("switch_on_circuit", circuit="Sauna")  # reported_other
    cloud.circuit(SAUNA)["remoteState"] = "RemoteON"
    cloud.panel_reports[SAUNA] = PanelReport(missing=True)
    await run("switch_off_circuit", circuit="Water Heater")  # untested, reported
    await run("switch_off_circuit", circuit="Sauna")  # watch_failed
    cloud.breakers[HOUSE_HUB] = [b for b in cloud.breakers[HOUSE_HUB] if b["id"] != SAUNA]
    cloud.breakers[HOUSE_HUB].append(
        breaker(SAUNA, "Sauna", "LB230-GST", 9, 2, 50, 0, 0, HOUSE_HUB)
    )
    cloud.panel_reports.clear()
    cloud._reporting.clear()
    cloud.circuit_patch_replies[SAUNA] = [LOST]
    await run("switch_off_circuit", circuit="Sauna")  # reported, no_answer_from_cloud
    cloud.circuit_patch_replies[SAUNA] = [503]
    await run("switch_on_circuit", circuit="Sauna")  # unknown, cloud_error
    cloud.circuit_patch_replies[SAUNA] = [204]
    await run("switch_on_circuit", circuit="Sauna")  # unknown, answer_not_understood
    for status in (400, 401, 429):
        cloud.circuit_patch_replies[SAUNA] = [status]
        await run("switch_on_circuit", circuit="Sauna")  # failed
    cloud.circuit_patch_replies[SAUNA] = [httpx2.ConnectError]
    await run("switch_on_circuit", circuit="Sauna")  # could_not_connect
    with monkeypatch.context() as narrowed:
        narrowed.setattr(client_module, "CIRCUIT_FIELDS", frozenset({"remoteTrip"}))
        await run("switch_on_circuit", circuit="Sauna")  # not_sendable
    for circuit in ("Workshop", "Kiln", "Pool Pump"):
        await run("switch_on_circuit", circuit=circuit)  # tripped, off_at_panel, locked
        await run("switch_off_circuit", circuit=circuit)
    cloud.hubs[1]["connected"] = False
    await run("switch_off_circuit", circuit="Lights", panel="Barn Panel")  # panel_offline
    for change, tool in (({"currentState": "NotCommunicating"}, "switch_on_circuit"),
                         ({"currentState": "undefined"}, "switch_off_circuit"),
                         ({"remoteState": "RemotePENDINGON"}, "switch_on_circuit"),
                         ({"remoteState": "RemoteERROR"}, "switch_off_circuit"),
                         ({"remoteState": "UNKNOWN"}, "switch_on_circuit")):  # fmt: skip
        cloud.circuit(HOUSE_LIGHTS).update({"currentState": "ManualON", "remoteState": "RemoteON",
                                            **change})  # fmt: skip
        await run(tool, circuit="Lights", panel="House Panel")
    expire_token_after_the_fresh_read(cloud, clock, httpx2.ReadTimeout)
    await run("switch_on_circuit", circuit="Sauna")  # sign_in_failed
    return results


async def test_every_outcome_and_reason_is_reached(cloud, clock, client, monkeypatch):
    results = await run_every_circuit_outcome(cloud, clock, client, monkeypatch)
    assert {(r["outcome"], r.get("reason")) for r in results} == {
        ("reported", None), ("reported", "no_answer_from_cloud"),
        ("accepted", "not_reported"), ("accepted", "reported_other"),
        ("accepted", "watch_failed"), ("unknown", "cloud_error"),
        ("unknown", "answer_not_understood"), ("failed", "cloud_refused"),
        ("failed", "sign_in_rejected"), ("failed", "rate_limited"),
        ("not_sent", "already_off"), ("not_sent", "already_on"),
        ("not_sent", "could_not_connect"), ("not_sent", "not_sendable"),
        ("not_sent", "tripped"), ("not_sent", "off_at_panel"), ("not_sent", "locked"),
        ("not_sent", "panel_offline"), ("not_sent", "not_reporting"),
        ("not_sent", "state_unknown"), ("not_sent", "remote_switch_busy"),
        ("not_sent", "remote_switch_fault"), ("not_sent", "remote_state_unknown"),
        ("not_sent", "sign_in_failed"),
    }  # fmt: skip
    for result in results:
        sent = result["outcome"] != "not_sent"
        has_warning = "switch_off_warning" in result
        assert has_warning == (sent and result["command"] == "switch_off_circuit"), result
        if has_warning:
            assert result["circuit"]["name"] in result["switch_off_warning"]
        assert result["state_note"] == STATE_NOTE
        assert ("untested" in result) == (result["circuit"]["name"] == "Water Heater")


async def test_only_the_confirmed_requests_go_out_and_none_twice(cloud, clock, client, monkeypatch):
    await run_every_circuit_outcome(cloud, clock, client, monkeypatch)
    for sent in cloud.sent:
        assert is_confirmed(sent.method, sent.path), (sent.method, sent.path)
        assert "IotWhems" not in sent.path or sent.method == "GET"  # nothing to a hub
        if "/ResidentialBreakers/" in sent.path:
            assert sent.method == "PATCH" and sent.query == {}
            assert sent.body in (OFF, ON) and type(next(iter(sent.body.values()))) is bool
            assert sent.headers["content-type"] == "application/json"
    assert {s.method for s in cloud.sent} <= {"GET", "POST", "PATCH"}
    # At most one circuit PATCH per call: between two, the home's panels are read fresh.
    steps = [s for s in cloud.timeline if s == PANEL_READ or s[0] == "PATCH"]
    for first, second in zip(steps, steps[1:], strict=False):
        assert not (first[0] == "PATCH" and second[0] == "PATCH"), steps
    # Watch reads go only to the circuit's own panel list: the House Panel here.
    for index, step in enumerate(cloud.timeline):
        if step[0] == "PATCH":
            later = cloud.timeline[index + 1 :]
            ends = later.index(PANEL_READ) if PANEL_READ in later else len(later)
            assert all(s in (HOUSE_LIST, ("POST", "/api/Person/login")) for s in later[:ends])


async def test_no_circuit_text_uses_brand_words_or_claims(cloud, clock, client, monkeypatch):
    results = [await data(client, "list_panels")]
    results += await run_every_circuit_outcome(cloud, clock, client, monkeypatch)
    tools = {t.name: t.description for t in await client.list_tools()}
    text = (
        json.dumps(results)
        + tools["switch_off_circuit"]
        + tools["switch_on_circuit"]
        + tools["list_panels"]
        + " ".join(CIRCUIT_INSTRUCTIONS)
    ).lower()
    for word in ("breaker", "hub", "remotetrip", "remoteon", "remotestate", "currentstate",
                 "manualon", "manualoff", "overloadtrip", "gfcifault", "notcommunicating",
                 "softwaretrip", "remotepending", "remotefailed", "remoteerror",
                 "remoteovervoltage", "undefined", "canremoteon", "confirmed", "succeeded",
                 "done", "branch", "channel", "load center", "leviton", "b30", "b11",
                 "1000_aaaa"):  # fmt: skip
        assert word not in text, word


async def test_one_log_line_with_the_outcome_and_reason_only(cloud, client, caplog):
    cloud.hubs[0]["connected"] = True
    with caplog.at_level(logging.INFO, logger="leviton_mcp.server"):
        await data(client, "switch_off_circuit", circuit="Sauna")
        await data(client, "switch_on_circuit", circuit="Kiln")
        await call(client, "switch_on_circuit", circuit="Nowhere")
    lines = [r.getMessage() for r in caplog.records if r.name == "leviton_mcp.server"]
    assert lines == [
        "Tool switch_off_circuit: called",
        "Tool switch_off_circuit: ok (reported)",
        "Tool switch_on_circuit: called",
        "Tool switch_on_circuit: ok (not_sent, off_at_panel)",
        "Tool switch_on_circuit: called",
        "Tool switch_on_circuit: UNKNOWN_CIRCUIT",
    ]


async def test_logs_hold_no_secret_circuit_name_or_key_even_at_debug(
    cloud, settings, clock, make_server, monkeypatch, caplog
):
    install_log_scrubbing()
    settings.token_path.unlink()
    cloud.login_replies = [(200, login_response(FRESH_TOKEN))]
    # The HTTP and websocket libraries are held at WARNING, as the service runs them: they
    # log whole request URLs.
    for name in ("httpx2", "httpcore2", "httpx", "httpcore", "websockets"):
        monkeypatch.setattr(logging.getLogger(name), "level", logging.WARNING)
    with caplog.at_level(logging.DEBUG):
        async with Client(make_server()) as client:
            await run_every_circuit_outcome(cloud, clock, client, monkeypatch)
    rendered = "\n".join(f"{r.getMessage()}\n{r.exc_text or ''}" for r in caplog.records)
    assert "Tool switch_off_circuit: ok (reported)" in rendered
    for leaked in (TOKEN, FRESH_TOKEN, PASSWORD, EMAIL, "Sauna", "Kiln", "Workshop",
                   "Pool Pump", "Water Heater", "Lights", SAUNA, HOUSE_LIGHTS, KILN,
                   "ResidentialBreakers", "remoteTrip", "remoteOn", HOUSE_HUB):  # fmt: skip
        assert leaked not in rendered, leaked


async def test_no_circuit_call_opens_a_websocket(no_network, cloud, clock, client, monkeypatch):
    await run_every_circuit_outcome(cloud, clock, client, monkeypatch)
    assert no_network == []


class Unexpected(Exception):  # noqa: N818
    """Not an HTTP error: nothing in the server expects it."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__("unexpected")


async def test_an_unexpected_failure_while_watching_still_returns_a_result(cloud, client):
    at_patch(cloud, lambda: cloud.get_replies.__setitem__(HOUSE_LIST[1], [Unexpected]))
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert (result["outcome"], result["reason"]) == ("accepted", "watch_failed")
    assert result["switch_off_warning"] == SENT_WARNING.format(name="Sauna", panel="House Panel")


@pytest.mark.parametrize(
    ("direction", "report", "after"),
    [
        ("off", PanelReport(handle="OverloadTrip", remote="RemoteOFF"),
         {"state": "tripped", "handle": "tripped", "remote": "off", "trip_cause": "overload"}),
        ("on", PanelReport(handle="ManualOFF", remote="RemoteON"),
         {"state": "off_at_panel", "handle": "off", "remote": "on"}),
    ],
)  # fmt: skip
async def test_the_asked_remote_state_with_the_handle_not_on_is_not_reported(
    cloud, client, direction, report, after
):
    """The remote switch alone is not the circuit's state: with the handle tripped or off,
    the circuit carries no power whatever the remote switch shows."""
    if direction == "on":
        remotely_off(cloud, SAUNA)
    cloud.panel_reports[SAUNA] = report
    result = await data(client, TOOLS[direction], circuit="Sauna")
    assert (result["outcome"], result["reason"], result["after"]) == (
        "accepted", "reported_other", after)  # fmt: skip


async def test_an_unexpected_failure_after_the_request_went_out_is_unknown_and_warned(
    cloud, client, caplog
):
    cloud.circuit_patch_replies[SAUNA] = [Unexpected]
    result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert (result["outcome"], result["reason"]) == ("unknown", "no_answer_from_cloud")
    assert result["after"] == ON_STATE  # still watched
    assert result["switch_off_warning"] == SENT_WARNING.format(name="Sauna", panel="House Panel")
    assert cloud.circuit_patches() == [(SAUNA, OFF)]


async def test_a_watch_read_logs_nothing_new(cloud, client, caplog):
    at_patch(cloud, lambda: cloud.get_replies.__setitem__(HOUSE_LIST[1], [Unexpected]))
    with caplog.at_level(logging.DEBUG, logger="leviton_mcp"):
        result = await data(client, "switch_off_circuit", circuit="Sauna")
    assert result["reason"] == "watch_failed"
    assert [r for r in caplog.records if r.name.startswith("leviton_mcp.leviton")] == []


async def test_list_panels_does_not_offer_a_circuit_the_tool_cannot_send(cloud, client):
    cloud.circuit(SAUNA)["id"] = "b-30"
    sauna = listed(await data(client, "list_panels"), "House Panel", "Sauna")
    assert (sauna["can_switch"], sauna["cannot_switch_reason"]) == (None, "not_remote_capable")
    assert code_of(await error(client, "switch_off_circuit", circuit="Sauna")) == "INTERNAL"
    assert sent_nothing(cloud)
