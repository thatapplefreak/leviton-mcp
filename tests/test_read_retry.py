"""A read answered with a passing server error (502, 503 or 504) is sent once more after
a short pause; nothing else is ever sent twice. Observed through the tools and the
requests the fake cloud received."""

import logging
from datetime import timedelta

import httpx2
import pytest

from .cloud import FRESH_TOKEN, TOKEN, daily, energy, login_response
from .conftest import NOW, code_of, data, error

SWITCHES = "/api/Residences/4101/iotSwitches"
DAY = "/api/Residences/getAllEnergyConsumptionForDay"
TWICE = (
    "[SERVICE_UNAVAILABLE] My Leviton answered with a server error twice. This usually "
    "passes within a minute or two."
)


def sends(cloud, path: str) -> list:
    return [s for s in cloud.sent if s.path == path]


def retry_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "once more" in r.getMessage()]


@pytest.mark.parametrize("status", [502, 503, 504])
async def test_a_passing_server_error_is_retried_once_after_a_pause(cloud, client, caplog, status):
    cloud.get_replies[SWITCHES] = [status]
    with caplog.at_level(logging.WARNING):
        result = await data(client, "list_devices")
    assert result["count"] == 4
    first, second = sends(cloud, SWITCHES)
    assert second.at - first.at >= 0.05  # the shortened 1-second pause
    (line,) = retry_lines(caplog)
    assert line == f"My Leviton answered HTTP {status}; sending the read once more"
    assert "/" not in line and "4101" not in line


async def test_two_server_errors_in_a_row_fail_with_a_message_that_it_passes(cloud, client):
    cloud.get_replies[SWITCHES] = [502, 504]
    assert await error(client, "list_devices") == TWICE
    assert len(sends(cloud, SWITCHES)) == 2


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (500, "SERVICE_UNAVAILABLE"),
        (429, "RATE_LIMITED"),
        (httpx2.ReadTimeout, "TIMEOUT"),
        (httpx2.ConnectError, "SERVICE_UNAVAILABLE"),
    ],
)
async def test_nothing_else_is_retried(cloud, client, caplog, reply, code):
    cloud.get_replies[SWITCHES] = [reply]
    with caplog.at_level(logging.WARNING):
        assert code_of(await error(client, "list_devices")) == code
    assert len(sends(cloud, SWITCHES)) == 1
    assert retry_lines(caplog) == []


async def test_the_login_is_never_retried(settings, cloud, client):
    settings.token_path.unlink()
    cloud.login_replies = [(502, {"error": {"statusCode": 502}})]
    assert code_of(await error(client, "list_devices")) == "SERVICE_UNAVAILABLE"
    assert len(cloud.logins()) == 1


async def test_a_command_request_is_never_retried(cloud, client):
    cloud.patch_replies[201] = [502]
    result = await data(client, "turn_off", device="Study Lamp")
    assert (result["devices"][0]["outcome"], result["devices"][0]["reason"]) == (
        "unknown",
        "cloud_error",
    )
    assert cloud.patches() == [(201, {"power": "OFF"})]


async def test_an_energy_read_is_retried_without_logging_its_query(cloud, client, caplog):
    cloud.energy = {"Day": (200, energy(lambda s: daily(["2026-03-10"], [s])))}
    cloud.get_replies[DAY] = [503]
    with caplog.at_level(logging.WARNING):
        await data(client, "usage", view="day")
    assert len(sends(cloud, DAY)) == 2
    (line,) = retry_lines(caplog)
    assert TOKEN not in line and "access_token" not in line and "Energy" not in line


async def test_the_read_after_a_sign_in_may_be_retried_once(cloud, client):
    """A rejected token means one sign-in and the read again; that read, too, may meet a
    passing server error and be sent once more. No other combination adds sends."""
    cloud.valid_tokens = {FRESH_TOKEN}
    cloud.login_replies = [(200, login_response(FRESH_TOKEN))]

    def after_login(item):
        if item[0] == "POST":
            cloud.get_replies[permissions] = [502]

    permissions = "/api/Person/00000000-1111-2222-3333-444444444444/residentialPermissions"
    cloud.timeline.hooks.append(after_login)
    await data(client, "list_devices")
    assert [s.headers["authorization"] for s in sends(cloud, permissions)] == [
        TOKEN,
        FRESH_TOKEN,
        FRESH_TOKEN,
    ]
    assert len(cloud.logins()) == 1


async def test_a_commands_fresh_read_is_retried_and_the_command_still_runs(cloud, client):
    await data(client, "list_devices")
    cloud.get_replies[SWITCHES] = [502]
    result = await data(client, "turn_off", device="Study Lamp")
    assert result["devices"][0]["outcome"] == "accepted"
    assert len(sends(cloud, SWITCHES)) == 3  # the list, then the command's read twice
    assert cloud.patches() == [(201, {"power": "OFF"})]


async def test_a_retried_read_does_not_count_towards_the_cap(cloud, clock, client):
    for second in range(30):
        clock.now = NOW + timedelta(seconds=second)
        cloud.get_replies[SWITCHES] = [502]
        await data(client, "turn_on", device="Study Lamp")
    assert len(cloud.patches()) == 30
    assert code_of(await error(client, "turn_on", device="Study Lamp")) == "COMMAND_LIMIT"
