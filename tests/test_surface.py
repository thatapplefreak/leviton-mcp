"""What every client sees: the tool list, the requests that go out, and what is scrubbed."""

import contextlib
import importlib
import json
import logging
import re
import socket

import httpx2
import pytest
from fastmcp import Client
from websockets.asyncio.client import connect as EARLY_CONNECT  # noqa: N812 (before the fixture)

from leviton_mcp import redact as redact_module
from leviton_mcp.errors import HomeError
from leviton_mcp.leviton.client import LevitonHttp
from leviton_mcp.redact import install_log_scrubbing
from leviton_mcp.server import INSTRUCTIONS

from .cloud import (
    BARN_HUB,
    EMAIL,
    FRESH_TOKEN,
    HOUSE_HUB,
    PASSWORD,
    RESIDENCE_ID,
    TOKEN,
    USER_ID,
    daily,
    energy,
    is_confirmed,
    login_response,
)
from .conftest import call, code_of, data

READ_TOOLS = {
    "list_devices": {"room", "kind"},
    "what_is_on": {"room"},
    "list_panels": set(),
    "usage": {"view", "panel", "circuit"},
    "current_draw": {"panel", "circuit"},
    "occupancy": {"room"},
}
# Reads files on the host only: read-only, but not open-world.
HISTORY_TOOL = {"history": {"device", "room", "kind", "changes", "since", "until", "limit"}}
COMMAND_TOOLS = {
    "turn_on": {"device", "room", "kind"},
    "turn_off": {"device", "room", "kind"},
    "set_brightness": {"device", "room", "kind", "brightness"},
    "set_speed": {"device", "room", "kind", "speed"},
}
CIRCUIT_TOOLS = {
    "switch_off_circuit": {"circuit", "panel"},
    "switch_on_circuit": {"circuit", "panel"},
}
TOOLS = (
    READ_TOOLS
    | HISTORY_TOOL
    | COMMAND_TOOLS
    | CIRCUIT_TOOLS
    | {"set_device_kind": {"device", "kind"}}
)
CHANGE_WORDS = ("set", "turn", "switch", "toggle", "update", "delete", "control", "command",
                "write", "patch", "bandwidth", "trip", "brighten")  # fmt: skip


@pytest.fixture(autouse=True)
def answers(cloud):
    week = energy(lambda s: daily([f"2026-03-0{d}" for d in range(3, 10)], [s] * 7))
    cloud.energy = {view: (200, week) for view in ("Day", "Week", "Month", "Year")}


async def run_every_tool(client) -> list:
    """Every tool, with every kind of target, as a client would call them."""
    calls = [
        ("list_devices", {}),
        ("list_devices", {"room": "Den", "kind": "fan"}),
        ("what_is_on", {}),
        ("list_panels", {}),
        ("current_draw", {}),
        ("current_draw", {"circuit": "Heat Pump"}),
        ("usage", {"view": "day"}),
        ("usage", {"view": "7_days", "panel": "House Panel"}),
        ("usage", {"view": "30_days", "circuit": "Well Pump"}),
        ("usage", {"view": "12_months"}),
        ("turn_on", {"device": "Den Hearth"}),
        ("turn_off", {"kind": "light"}),
        ("set_brightness", {"device": "Study Lamp", "brightness": 95}),
        ("set_brightness", {"kind": "light", "brightness": 30}),
        ("set_speed", {"kind": "fan", "room": "Den", "speed": "high"}),
        ("set_device_kind", {"device": "Den Hearth", "kind": "open_flame_appliance"}),
        ("turn_on", {"kind": "appliance", "room": "Den"}),
        ("turn_on", {"kind": "open_flame_appliance"}),
        ("set_device_kind", {"device": "Den Hearth", "kind": "no_override"}),
        ("list_devices", {"room": "Nowhere"}),
        ("occupancy", {}),
        ("history", {}),
        ("history", {"room": "Den", "changes": "state", "limit": 5}),
    ]
    return [await call(client, name, **arguments) for name, arguments in calls]


async def test_exactly_the_fourteen_tools_exist(client):
    tools = await client.list_tools()
    assert {t.name for t in tools} == set(TOOLS) and len(tools) == 14


async def test_the_read_tools_are_annotated_as_reads(client):
    for tool in await client.list_tools():
        if tool.name not in READ_TOOLS:
            continue
        hints = tool.annotations
        assert hints.read_only_hint is True, tool.name
        assert hints.idempotent_hint is True, tool.name
        assert hints.open_world_hint is True, tool.name
        assert hints.destructive_hint in (None, False), tool.name


async def test_the_history_tool_reads_only_files_on_the_host(client):
    (tool,) = [t for t in await client.list_tools() if t.name == "history"]
    hints = tool.annotations
    assert hints.read_only_hint is True and hints.idempotent_hint is True
    assert hints.open_world_hint is False
    assert hints.destructive_hint in (None, False)
    text = " ".join(tool.description.split())
    assert "never contacts the cloud" in text and "gap" in text


async def test_the_tools_that_change_things_are_annotated_so(client):
    for tool in await client.list_tools():
        if tool.name in READ_TOOLS or tool.name in HISTORY_TOOL:
            continue
        hints = tool.annotations
        assert hints.read_only_hint is False, tool.name
        # Only the circuit tools are destructive (step 4).
        assert hints.destructive_hint is (tool.name in CIRCUIT_TOOLS), tool.name
        assert hints.open_world_hint is True, tool.name
        # Commands are not idempotent, to discourage repeating a call; the kind override is.
        assert hints.idempotent_hint is (tool.name == "set_device_kind"), tool.name


# list_panels describes circuit states and whether a circuit can be switched (step 4): a
# description of state, not an offer to change it.
LIST_PANELS_STATES = (
    "For metered circuits, whether each is on, remotely off, off at the panel or tripped, "
    "and whether it can be switched remotely now."
)


async def test_no_read_tool_offers_to_change_anything(client):
    for tool in await client.list_tools():
        if tool.name not in READ_TOOLS and tool.name not in HISTORY_TOOL:
            continue
        description = " ".join(tool.description.split())
        if tool.name == "list_panels":
            assert LIST_PANELS_STATES in description
            description = description.replace(LIST_PANELS_STATES, "")
        words = tool.name.split("_") + description.lower().replace(",", " ").split()
        words = [w for w in words if w.strip(".:;") not in COMMAND_TOOLS]  # a mention only
        assert not any(word.startswith(CHANGE_WORDS) for word in words), tool.name


async def test_the_command_inputs_take_only_the_allowed_values(client):
    tools = {t.name: t.input_schema["properties"] for t in await client.list_tools()}
    kinds = ["light", "fan", "appliance", "open_flame_appliance"]
    for name in ("turn_on", "turn_off"):
        assert enum_of(tools[name]["kind"]) == kinds
    assert enum_of(tools["set_brightness"]["kind"]) == ["light"]
    assert enum_of(tools["set_speed"]["kind"]) == ["fan"]
    assert enum_of(tools["set_speed"]["speed"]) == ["low", "medium", "high", "max"]
    brightness = tools["set_brightness"]["brightness"]
    assert (brightness["type"], brightness["minimum"], brightness["maximum"]) == ("integer", 1, 100)
    assert enum_of(tools["set_device_kind"]["kind"]) == [*kinds, "no_override"]


def enum_of(schema: dict) -> list:
    """The allowed values of a schema property, whether optional or not."""
    for option in [schema, *schema.get("anyOf", [])]:
        if "enum" in option:
            return option["enum"]
        if "const" in option:
            return [option["const"]]
    raise AssertionError(schema)


async def test_the_command_descriptions_say_what_clients_must_know(client):
    tools = {t.name: " ".join(t.description.split()) for t in await client.list_tools()}
    assert "last speed" in tools["turn_on"] and "flame warning" in tools["turn_on"]
    for phrase in ("nearest allowed value", "says what was set", "is turned on",
                   "skipped", "refused when named", "turn_off"):  # fmt: skip
        assert phrase in tools["set_brightness"], phrase
    assert "off is turned on at that speed" in tools["set_speed"]
    for name in COMMAND_TOOLS:
        assert (
            "Returns as soon as the cloud answers: each device's outcome says whether the "
            "cloud accepted the command and what the cloud now records, never whether the "
            "device itself changed." in tools[name]
        ), name
    assert "flame" not in tools["turn_off"] and "speed" not in tools["turn_off"]
    assert (
        "a fan's speed (low, medium, high, max), also while it is off: that is the speed "
        "turn_on uses." in tools["list_devices"]
    )


async def test_the_circuit_tools_take_one_circuit_and_an_optional_panel(client):
    tools = {t.name: t for t in await client.list_tools()}
    for name in CIRCUIT_TOOLS:
        schema = tools[name].input_schema
        assert schema["required"] == ["circuit"], name
        circuit, panel = schema["properties"]["circuit"], schema["properties"]["panel"]
        assert circuit["type"] == "string"
        assert circuit["description"] == (
            "One circuit, by its name from list_panels, case ignored."
        )
        assert panel["description"] == (
            "The panel the circuit is in, case ignored; needed only when two panels have a "
            "circuit of that name."
        )
        assert {o.get("type") for o in panel["anyOf"]} == {"string", "null"}
        hints = tools[name].annotations
        assert (hints.read_only_hint, hints.destructive_hint, hints.idempotent_hint,
                hints.open_world_hint) == (False, True, False, True), name  # fmt: skip


async def test_the_circuit_descriptions_say_what_clients_must_know(client):
    tools = {t.name: " ".join(t.description.split()) for t in await client.list_tools()}
    off, on = tools["switch_off_circuit"], tools["switch_on_circuit"]
    for phrase in (
        "Switches off one metered circuit",
        "named exactly",
        "cuts power to everything on that circuit, which this server cannot know",
        "switch-off warning that you must pass on to the owner",
        "still shows on at its handle in the panel and must not be treated as safe to work on",
        "Switching off the circuit that feeds the machine this server runs on, the home's "
        "internet connection or the panel's own link to the cloud would cut this server off, "
        "so it could not switch the circuit back on: this is not refused, so mention it to "
        "the owner when it may apply.",
        "The server waits up to about 25 seconds for the panel to report, and the outcome says "
        "whether the panel reported the circuit off or only the cloud accepted the request.",
        "has been run against the real service once, on one circuit",
    ):
        assert phrase in off, phrase
    for phrase in (
        "Switches on one metered circuit that is remotely off",
        "restores power to everything on that circuit",
        "A circuit that is off at its handle or tripped cannot be switched on remotely: it has "
        "to be switched on or reset at the panel",
        "The server waits up to about 25 seconds for the panel to report, and the outcome says "
        "whether the panel reported the circuit on or only the cloud accepted the request.",
        "has been run against the real service once, on one circuit",
    ):
        assert phrase in on, phrase
    assert "warning" not in on


async def test_no_input_is_a_brand_id(client):
    for tool in await client.list_tools():
        properties = set(tool.input_schema.get("properties", {}))
        assert properties == TOOLS[tool.name], tool.name
        assert not any("id" in p.lower() for p in properties)


async def test_tool_names_and_descriptions_are_brand_neutral(client):
    for tool in await client.list_tools():
        text = (tool.name + json.dumps(tool.input_schema) + tool.description).lower()
        assert "leviton" not in text, tool.name


async def test_the_server_instructions_say_what_clients_must_know():
    text = " ".join(INSTRUCTIONS.split())
    for phrase in (
        "Seven tools read and seven change things",
        "`history` lists recorded changes and the monitoring windows for the period. Changes "
        "during a gap are missing: say so, and never say nothing happened when part of the "
        "period was not monitored. Pass `source`/`via` on as described by the result's notes.",
        "`occupancy` gives each occupancy-reporting device's room as occupied or empty, as the "
        "cloud last recorded it.",
        "only send a command the owner asked for in this conversation, once",
        "`appliance` includes open-flame appliances; `light` never includes an appliance",
        "`flame_warning` must always be passed on to the owner",
        "Commands return as soon as the cloud answers. `accepted` means the cloud accepted "
        "the command and `recorded` is what the cloud now records; neither shows that the "
        "device itself changed, and `list_devices` shows the same record. Report it to the "
        "owner as accepted by the cloud, not as a change to the device; if the owner needs "
        "to be sure, they can check the device.",
        "`same_state`: the cloud already recorded that state before the command; the "
        "request was still sent.",
        "`unknown`: whether the command was applied is not known. Read the device's state "
        "with `list_devices` before sending another command, and tell the owner.",
        "`failed`: the cloud refused. `not_sent`, `refused_offline`, `skipped`: nothing was "
        "sent to that device. `could_not_connect`: the cloud could not be reached, nothing "
        "changed.",
        "Never resend a command on your own, whatever the outcome.",
        "An error from a command tool means nothing was sent: once anything has been sent, "
        "a command always returns a result.",
        '`SERVICE_UNAVAILABLE` after "a server error twice" is usually brief: tell the '
        "owner; a read may be tried again later.",
        "`COMMAND_LIMIT` means a runaway loop was suspected and nothing was sent",
        "`set_device_kind`",
        "as the cloud last recorded",
        "last known",
        "last reported change",
        "never estimate",
        "never pick a substitute",
        "`[CODE] message`",
        "`TWO_FACTOR_REQUIRED` and `ACCOUNT_LOCKED` need the owner",
        "`AUTH_FAILURE` after the password was rejected also needs the owner",
        "`AUTH_FAILURE` after a fresh token was rejected, and `RATE_LIMITED`, clear by "
        "themselves after 15 minutes",
        "do not retry",
    ):
        assert phrase in text, phrase
    for gone in ("unconfirmed", "no_device_message", "live connection", "confirmed it"):
        assert gone not in text, gone


CIRCUIT_INSTRUCTIONS = (
    "`switch_off_circuit` and `switch_on_circuit` switch one metered circuit in the owner's "
    "electrical panel, by its name from `list_panels` (with its panel if two panels share the "
    "name). Only send one when the owner asked for that circuit in this conversation, once. "
    "Nothing switches several circuits or a whole panel.",
    "Always pass on a `switch_off_warning`. A circuit switched off this way still looks on at "
    "its handle in the panel: never describe it as safe to work on.",
    "Switching off the circuit that feeds this server, the home's internet connection or the "
    "panel's link to the cloud would leave the server unable to switch it back on. The server "
    "does not know what a circuit feeds and does not refuse: mention it to the owner when it "
    "may apply.",
    "`reported`: the panel itself reported the new state. `accepted`: the cloud accepted the "
    "request but the panel had not reported the new state, or reported another; say exactly "
    "that. `unknown`, `failed` and `not_sent` mean what they mean for devices.",
    "A circuit that is `off_at_panel` or `tripped` can only be switched on or reset at the "
    "panel by a person.",
    "Circuit states in `list_panels`: `on`, `remotely_off`, `off_at_panel`, `tripped`, "
    "`not_reporting`, `unknown` (see `state_note`).",
    "Never resend a circuit command on your own, whatever the outcome.",
)


async def test_the_server_instructions_say_how_to_word_circuit_outcomes():
    text = " ".join(INSTRUCTIONS.split())
    for phrase in CIRCUIT_INSTRUCTIONS:
        assert phrase in text, phrase


async def test_no_result_contains_an_identifier_or_a_secret(cloud, settings, client):
    settings.token_path.unlink()
    cloud.login_replies = [(200, login_response(FRESH_TOKEN))]
    results = await run_every_tool(client)
    text = json.dumps([r.structured_content for r in results]) + "".join(
        c.text for r in results for c in r.content
    )
    for leaked in (TOKEN, FRESH_TOKEN, EMAIL, PASSWORD, USER_ID, str(RESIDENCE_ID), HOUSE_HUB,
                   BARN_HUB, "SER0000", "192.0.2.", "00:00:5E", "Example Lane", "client_id",
                   "client-0001", "rssi", "chgReason", "conn-0001", "IotSwitch"):  # fmt: skip
        assert leaked not in text, leaked
    for key in ('"id"', '"serial', '"mac"', '"localIP"', '"key"', '"residenceId"'):
        assert key not in text, key


async def test_only_the_login_post_and_the_confirmed_gets_are_sent(cloud, settings, client):
    settings.token_path.unlink()
    cloud.login_replies = [(200, login_response(FRESH_TOKEN))]
    results = await run_every_tool(client)
    errors = [r.content[0].text for r in results if r.is_error]
    assert len(errors) == 1 and code_of(errors[0]) == "UNKNOWN_ROOM", errors  # the wrong room
    for sent in cloud.sent:
        assert is_confirmed(sent.method, sent.path), (sent.method, sent.path)
    assert {s.method for s in cloud.sent} == {"GET", "POST", "PATCH"}
    (login,) = cloud.logins()
    assert login.body == {"email": EMAIL, "password": PASSWORD}  # never a code
    assert all(s.body is None for s in cloud.reads())
    for sent in cloud.sent:
        assert sent.headers["accept"] == "application/json"
        assert sent.headers["user-agent"] == "Mozilla/5.0"
    patches = [s for s in cloud.sent if s.method == "PATCH"]
    assert patches
    for sent in patches:
        assert re.fullmatch(r"/api/IotSwitches/[0-9]+", sent.path)
        assert sent.body in ({"power": "ON"}, {"power": "OFF"}) or (
            list(sent.body) == ["brightness"] and type(sent.body["brightness"]) is int
        )
        assert sent.query == {} and sent.headers["authorization"] == FRESH_TOKEN
        assert sent.headers["content-type"] == "application/json"
    for sent in cloud.reads():
        if "EnergyConsumption" in sent.path:
            assert sent.query["access_token"] == FRESH_TOKEN
            assert sent.query["timezone"] == "America/Denver"
            assert "authorization" not in sent.headers
        else:
            assert sent.headers["authorization"] == FRESH_TOKEN  # raw, no "Bearer"
            assert sent.query == {}


@pytest.mark.parametrize(
    ("method", "path", "query", "body"),
    [
        ("PATCH", "/IotSwitches/1", {}, {"power": "ON", "brightness": 50}),
        ("PATCH", "/IotSwitches/1", {}, {"identify": 3}),
        ("PATCH", "/IotSwitches/1", {}, {"bandwidth": 1}),
        ("PATCH", "/IotSwitches/1", {}, {}),
        ("PATCH", "/IotSwitches/1", {}, None),
        ("PATCH", "/IotSwitches/1", {}, {"power": "on"}),
        ("PATCH", "/IotSwitches/1", {}, {"power": True}),
        ("PATCH", "/IotSwitches/1", {}, {"brightness": 0}),
        ("PATCH", "/IotSwitches/1", {}, {"brightness": 101}),
        ("PATCH", "/IotSwitches/1", {}, {"brightness": 50.5}),
        ("PATCH", "/IotSwitches/1", {}, {"brightness": 50.0}),
        ("PATCH", "/IotSwitches/1", {}, {"brightness": "50"}),
        ("PATCH", "/IotSwitches/1", {}, {"brightness": True}),
        ("PATCH", "/IotSwitches/1", {"filter": "x"}, {"power": "ON"}),
        ("PATCH", "/IotSwitches/abc", {}, {"power": "ON"}),
        ("PATCH", "/IotSwitches/1/extra", {}, {"power": "ON"}),
        ("PATCH", "/IotSwitches/١", {}, {"power": "ON"}),  # a digit, but not 0-9
        ("PATCH", "/IotWhems/1000_AAAA_0001", {}, {"bandwidth": 1}),
        ("PATCH", "/ResidentialBreakers/b-10", {}, {"remoteTrip": True}),
        ("PATCH", "/ResidentialBreakers/b-10", {}, {"remoteOn": True}),
        # Circuit requests: only the two bodies, each a single JSON true (step 4).
        ("PATCH", "/ResidentialBreakers/b10", {}, {"remoteTrip": False}),
        ("PATCH", "/ResidentialBreakers/b10", {}, {"remoteOn": False}),
        ("PATCH", "/ResidentialBreakers/b10", {}, {"remoteTrip": 1}),
        ("PATCH", "/ResidentialBreakers/b10", {}, {"remoteOn": 1.0}),
        ("PATCH", "/ResidentialBreakers/b10", {}, {"remoteTrip": "true"}),
        ("PATCH", "/ResidentialBreakers/b10", {}, {"remoteTrip": None}),
        ("PATCH", "/ResidentialBreakers/b10", {}, {"remoteTrip": True, "remoteOn": True}),
        ("PATCH", "/ResidentialBreakers/b10", {}, {"remoteTrip": True, "name": "x"}),
        ("PATCH", "/ResidentialBreakers/b10", {}, {"remoteState": "RemoteOFF"}),
        ("PATCH", "/ResidentialBreakers/b10", {}, {"locked": False}),
        ("PATCH", "/ResidentialBreakers/b10", {}, {"blinkLED": True}),
        ("PATCH", "/ResidentialBreakers/b10", {}, {}),
        ("PATCH", "/ResidentialBreakers/b10", {}, None),
        ("PATCH", "/ResidentialBreakers/b10", {}, [{"remoteTrip": True}]),
        ("PATCH", "/ResidentialBreakers/b10", {}, {"power": "OFF"}),  # a switch body
        ("PATCH", "/IotSwitches/1", {}, {"remoteTrip": True}),  # a circuit body
        ("PATCH", "/IotSwitches/1", {}, {"remoteOn": True}),
        ("PATCH", "/ResidentialBreakers/b10", {"filter": "x"}, {"remoteTrip": True}),
        ("PATCH", "/ResidentialBreakers/b10", {"access_token": "x"}, {"remoteOn": True}),
        ("PATCH", "/ResidentialBreakers/b/10", {}, {"remoteTrip": True}),
        ("PATCH", "/ResidentialBreakers/b.10", {}, {"remoteTrip": True}),
        ("PATCH", "/ResidentialBreakers/b_10", {}, {"remoteTrip": True}),
        ("PATCH", "/ResidentialBreakers/", {}, {"remoteTrip": True}),
        ("PATCH", "/ResidentialBreakers/b10/x", {}, {"remoteTrip": True}),
        ("PATCH", "/ResidentialBreakers/b١0", {}, {"remoteTrip": True}),  # not ASCII
        ("PATCH", "/IotWhems/1000_AAAA_0001", {}, {"remoteTrip": True}),
        ("PATCH", "/IotWhems/1000_AAAA_0001", {}, {"bandwidth": 0}),
        ("PATCH", "/IotWhemS/1000AAAA0001", {}, {"remoteOn": True}),
        ("PATCH", "/ResidentialBreakerPanels/1", {}, {"remoteTrip": True}),
        ("PATCH", "/IotCts/31", {}, {"remoteTrip": True}),
        ("GET", "/ResidentialBreakers/b10", {}, None),
        ("PUT", "/ResidentialBreakers/b10", {}, {"remoteTrip": True}),
        ("DELETE", "/ResidentialBreakers/b10", {}, None),
        ("POST", "/ResidentialBreakers/b10", {}, {"remoteTrip": True}),
        ("POST", "/ResidentialBreakers/b10/remoteTrip", {}, None),
        ("POST", "/Person/login", {"include": "user"}, [{"email": "a", "password": "b"}]),
        ("PATCH", "/IotCts/31", {}, {"power": "ON"}),
        ("PATCH", "/ResidentialBreakerPanels/1", {}, {"power": "OFF"}),
        ("PUT", "/IotSwitches/1", {}, {"power": "ON"}),
        ("DELETE", "/IotSwitches/1", {}, None),
        ("GET", "/IotSwitches/1", {}, None),
        ("POST", "/IotSwitches/1", {}, {"power": "ON"}),
        ("GET", "/Person/abc", {}, None),
        ("GET", "/Residences/1/residentialBreakerPanels", {}, None),
        ("POST", "/Person/logout", {}, None),
        (
            "POST",
            "/Person/login",
            {"include": "user"},
            {"email": "a", "password": "b", "code": "1"},
        ),
        ("POST", "/Person/login", {}, {"email": "a", "password": "b"}),
        ("GET", "/Residences/1/iotSwitches", {"filter": "x"}, None),
        ("GET", "/Residences/1/iotSwitches", {}, {"x": 1}),
        ("GET", "/Residences/getAllEnergyConsumptionForDay", {"id": "1", "startDay": "x"}, None),
        ("GET", "/Residences/../Person/1/iotSwitches", {}, None),
    ],
)
async def test_the_client_refuses_any_other_request_before_the_network(method, path, query, body):
    sent = []
    client = LevitonHttp(httpx2.MockTransport(lambda request: sent.append(request)))
    with pytest.raises(HomeError) as raised:
        await client.send(method, path, query=query, body=body)
    assert raised.value.code == "INTERNAL"
    assert sent == []
    await client.close()


@pytest.mark.parametrize(
    "body", [{"power": "ON"}, {"power": "OFF"}, {"brightness": 1}, {"brightness": 100}]
)
async def test_the_client_sends_the_confirmed_switch_patch(body):
    sent = []

    def answer(request):
        sent.append(request)
        return httpx2.Response(200, json={})

    client = LevitonHttp(httpx2.MockTransport(answer))
    reply = await client.send("PATCH", "/IotSwitches/201", token=TOKEN, body=body)
    assert reply.status == 200
    (request,) = sent
    assert request.method == "PATCH" and request.url.path == "/api/IotSwitches/201"
    assert request.url.query == b""
    assert json.loads(request.content) == body
    assert request.headers["content-type"] == "application/json"
    assert request.headers["authorization"] == TOKEN
    await client.close()


@pytest.mark.parametrize("body", [{"remoteTrip": True}, {"remoteOn": True}])
@pytest.mark.parametrize("circuit_id", ["b10", "B7x9QZ", "0123456789abcdef"])
async def test_the_client_sends_the_two_confirmed_circuit_patches(body, circuit_id):
    sent = []

    def answer(request):
        sent.append(request)
        return httpx2.Response(200, json={})

    client = LevitonHttp(httpx2.MockTransport(answer))
    reply = await client.send("PATCH", f"/ResidentialBreakers/{circuit_id}", token=TOKEN, body=body)
    assert reply.status == 200
    (request,) = sent
    assert request.method == "PATCH"
    assert request.url.path == f"/api/ResidentialBreakers/{circuit_id}"
    assert request.url.query == b""
    assert request.content in (b'{"remoteTrip":true}', b'{"remoteOn":true}')
    assert json.loads(request.content) == body
    assert request.headers["content-type"] == "application/json"
    assert request.headers["authorization"] == TOKEN  # raw, no "Bearer"
    assert request.headers["accept"] == "application/json"
    assert request.headers["user-agent"] == "Mozilla/5.0"
    await client.close()


async def test_a_timeout_is_reported_as_such(cloud, client):
    cloud.fail = httpx2.ReadTimeout
    result = await call(client, "list_devices")
    assert code_of(result.content[0].text) == "TIMEOUT"


async def test_an_unreachable_service(cloud, client):
    cloud.fail = httpx2.ConnectError
    result = await call(client, "list_panels")
    assert code_of(result.content[0].text) == "SERVICE_UNAVAILABLE"


async def test_logs_hold_no_password_or_token_even_at_debug(cloud, settings, make_server, caplog):
    install_log_scrubbing()
    settings.token_path.unlink()
    cloud.valid_tokens = {FRESH_TOKEN}
    cloud.login_replies = [(200, login_response(FRESH_TOKEN))]
    with caplog.at_level(logging.DEBUG):
        async with Client(make_server()) as client:
            await run_every_tool(client)
    rendered = "\n".join(f"{r.getMessage()}\n{r.exc_text or ''}" for r in caplog.records)
    assert "EnergyConsumption" in rendered or "Tool usage: ok" in rendered
    for secret in (TOKEN, FRESH_TOKEN, PASSWORD, EMAIL):
        assert secret not in rendered


async def test_the_email_in_a_cached_login_is_scrubbed_without_a_sign_in(
    cloud, client, monkeypatch, caplog
):
    """The cached login response holds the account's email. With a cached token no
    sign-in loads the credentials, so the cached response itself registers it."""
    install_log_scrubbing()
    monkeypatch.setattr(redact_module, "_known_secrets", set())
    await data(client, "turn_on", device="Study Lamp")
    assert cloud.logins() == []
    logging.getLogger("leviton_mcp.test").warning("stray %s", EMAIL)
    rendered = "\n".join(r.getMessage() for r in caplog.records)
    assert "stray ***" in rendered and EMAIL not in rendered


async def test_one_log_line_per_call_and_outcome_without_arguments(client, caplog):
    with caplog.at_level(logging.INFO, logger="leviton_mcp.server"):
        await data(client, "list_devices", room="Sunroom")
        await call(client, "usage", view="day", circuit="Mystery Circuit")
    lines = [r.getMessage() for r in caplog.records if r.name == "leviton_mcp.server"]
    assert lines == [
        "Tool list_devices: called",
        "Tool list_devices: ok",
        "Tool usage: called",
        "Tool usage: UNKNOWN_CIRCUIT",
    ]


async def test_errors_name_files_without_their_directory(settings, client, tmp_path):
    """A full path holds the owner's user name; clients get the file name only."""
    settings.kind_overrides_path.parent.mkdir(parents=True, exist_ok=True)
    settings.kind_overrides_path.write_text("{}")
    settings.kind_overrides_path.chmod(0o644)
    text = (await call(client, "list_devices")).content[0].text
    assert "kind-overrides.json" in text and str(tmp_path) not in text
    settings.kind_overrides_path.unlink()
    settings.token_path.chmod(0o640)
    text = (await call(client, "what_is_on")).content[0].text
    assert "token.json" in text and str(tmp_path) not in text


async def test_no_tool_run_in_full_opens_a_websocket(no_network, client):
    await run_every_tool(client)
    assert no_network == []


@pytest.mark.parametrize("module", ["websockets", "websockets.asyncio.client",
                                    "websockets.sync.client"])  # fmt: skip
def test_any_websocket_attempt_is_caught(no_network, module):
    """The guard the no-network fixture installs: an attempt fails at once and is recorded,
    and the fixture then fails the test at teardown."""
    with pytest.raises(AssertionError, match="may open a websocket"):
        importlib.import_module(module).connect("wss://socket.example.invalid")
    assert no_network == [("websocket", "wss://socket.example.invalid")]
    no_network.clear()  # expected here, so that teardown passes


async def test_a_swallowed_attempt_through_an_early_import_is_still_caught(no_network):
    """A connect function imported before the fixture ran is not replaced, but it still has
    to look up the host or open a socket: that is recorded even when the error is
    swallowed, so the test fails at teardown."""
    try:
        async with EARLY_CONNECT("wss://socket.example.invalid", open_timeout=1):
            pass
    except Exception:  # noqa: S110 (swallowed on purpose: the record must survive it)
        pass
    assert ("name lookup", "socket.example.invalid") in no_network
    no_network.clear()  # expected here, so that teardown passes


async def test_a_swallowed_socket_connection_is_still_caught(no_network):
    with contextlib.suppress(Exception):
        socket.create_connection(("192.0.2.1", 443), timeout=0.1)
    assert no_network and no_network[0][0] in ("socket", "name lookup")
    no_network.clear()
