"""What every client sees: the tool list, the requests that go out, and what is scrubbed."""

import json
import logging

import httpx2
import pytest
from fastmcp import Client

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

TOOLS = {
    "list_devices": {"room", "kind"},
    "what_is_on": {"room"},
    "list_panels": set(),
    "usage": {"view", "panel", "circuit"},
    "current_draw": {"panel", "circuit"},
}
CHANGE_WORDS = ("set", "turn", "switch", "toggle", "update", "delete", "control", "command",
                "write", "patch", "bandwidth", "trip", "brighten")  # fmt: skip


@pytest.fixture(autouse=True)
def answers(cloud):
    week = energy(lambda s: daily([f"2026-03-0{d}" for d in range(3, 10)], [s] * 7))
    cloud.energy = {view: (200, week) for view in ("Day", "Week", "Month", "Year")}


async def run_every_tool(client) -> list:
    """Every tool, with every kind of scope, as a client would call them."""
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
        ("list_devices", {"room": "Nowhere"}),
    ]
    return [await call(client, name, **arguments) for name, arguments in calls]


async def test_exactly_the_five_read_tools_exist(client):
    tools = await client.list_tools()
    assert {t.name for t in tools} == set(TOOLS)


async def test_every_tool_is_annotated_as_a_read(client):
    for tool in await client.list_tools():
        hints = tool.annotations
        assert hints.read_only_hint is True, tool.name
        assert hints.idempotent_hint is True, tool.name
        assert hints.open_world_hint is True, tool.name
        assert hints.destructive_hint in (None, False), tool.name


async def test_no_tool_offers_to_change_anything(client):
    for tool in await client.list_tools():
        words = tool.name.split("_") + tool.description.lower().replace(",", " ").split()
        assert not any(word.startswith(CHANGE_WORDS) for word in words), tool.name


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
    for phrase in (
        "Nothing in the home can be changed",
        "as the cloud last recorded",
        "last known",
        "last reported change",
        "never estimate",
        "never pick a substitute",
        "`[CODE] message`",
        "`TWO_FACTOR_REQUIRED`, `AUTH_FAILURE` and\n  `ACCOUNT_LOCKED` need the owner",
        "do not retry",
    ):
        assert phrase in INSTRUCTIONS, phrase


async def test_no_result_contains_an_identifier_or_a_secret(cloud, settings, client):
    settings.token_path.unlink()
    cloud.login_replies = [(200, login_response(FRESH_TOKEN))]
    results = await run_every_tool(client)
    text = json.dumps([r.structured_content for r in results]) + "".join(
        c.text for r in results for c in r.content
    )
    for leaked in (TOKEN, FRESH_TOKEN, EMAIL, PASSWORD, USER_ID, str(RESIDENCE_ID), HOUSE_HUB,
                   BARN_HUB, "SER0000", "192.0.2.", "00:00:5E", "Example Lane"):  # fmt: skip
        assert leaked not in text, leaked
    for key in ('"id"', '"serial', '"mac"', '"localIP"', '"key"', '"residenceId"'):
        assert key not in text, key


async def test_only_the_login_post_and_the_confirmed_gets_are_sent(cloud, settings, client):
    settings.token_path.unlink()
    cloud.login_replies = [(200, login_response(FRESH_TOKEN))]
    results = await run_every_tool(client)
    assert [r.is_error for r in results] == [False] * 10 + [True]  # only the wrong room fails
    assert code_of(results[-1].content[0].text) == "UNKNOWN_ROOM"
    for sent in cloud.sent:
        assert is_confirmed(sent.method, sent.path), (sent.method, sent.path)
    assert {s.method for s in cloud.sent} == {"GET", "POST"}
    (login,) = cloud.logins()
    assert login.body == {"email": EMAIL, "password": PASSWORD}  # never a code
    assert all(s.body is None for s in cloud.reads())
    for sent in cloud.sent:
        assert sent.headers["accept"] == "application/json"
        assert sent.headers["user-agent"] == "Mozilla/5.0"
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
        ("PATCH", "/IotSwitches/1", {}, {"power": "ON"}),
        ("PATCH", "/IotWhems/1000_AAAA_0001", {}, {"bandwidth": 1}),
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
