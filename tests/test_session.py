"""The My Leviton session and finding the home, observed through the tools."""

import asyncio
import json
import stat
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastmcp import Client

from .cloud import (
    ACCOUNT_ID,
    EMAIL,
    FRESH_TOKEN,
    PASSWORD,
    TOKEN,
    USER_ID,
    login_response,
)
from .conftest import NOW, code_of, data, error, write_probe_token

FRESH = login_response(FRESH_TOKEN, created="2026-03-10T21:00:00.000Z")


def cached(settings) -> dict:
    return json.loads(settings.token_path.read_text())


async def test_a_valid_cached_token_from_the_probe_means_no_login(cloud, client):
    await data(client, "list_devices")
    assert cloud.logins() == []
    assert all(s.headers["authorization"] == TOKEN for s in cloud.reads())


async def test_a_missing_cache_means_one_login_and_a_private_cache(settings, cloud, client):
    settings.token_path.unlink()
    settings.state_dir.chmod(0o755)
    cloud.login_replies = [(200, FRESH)]
    await data(client, "list_devices")
    await data(client, "what_is_on")
    (login,) = cloud.logins()
    assert login.path == "/api/Person/login" and login.query == {"include": "user"}
    assert login.body == {"email": EMAIL, "password": PASSWORD}
    assert cached(settings) == FRESH  # the whole login response
    assert stat.S_IMODE(settings.token_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(settings.state_dir.stat().st_mode) == 0o700
    assert all(s.headers["authorization"] == FRESH_TOKEN for s in cloud.reads())


async def test_an_expired_token_means_one_login(settings, cloud, client, clock):
    clock.now = NOW + timedelta(days=60)  # created the day before NOW, with a 60-day life
    cloud.login_replies = [(200, FRESH)]
    await data(client, "list_devices")
    assert len(cloud.logins()) == 1
    assert cached(settings)["id"] == FRESH_TOKEN


async def test_a_token_is_renewed_an_hour_before_it_expires(settings, cloud, client, clock):
    expires = datetime(2026, 3, 9, 15, 0, tzinfo=UTC) + timedelta(days=60)  # created + ttl
    clock.now = expires - timedelta(minutes=61)
    await data(client, "list_devices")
    assert cloud.logins() == []
    clock.now = expires - timedelta(minutes=59)
    cloud.login_replies = [(200, FRESH)]
    await data(client, "list_devices")
    assert len(cloud.logins()) == 1


async def test_a_token_without_created_and_ttl_is_used_until_rejected(
    settings, cloud, client, clock
):
    write_probe_token(settings, {"id": TOKEN, "userId": USER_ID})
    clock.now = NOW + timedelta(days=400)
    await data(client, "list_devices")
    assert cloud.logins() == []


@pytest.mark.parametrize("content", ["not json", "[]", '{"id": 7}', '{"userId": "x"}'])
async def test_an_unreadable_cache_is_discarded(settings, cloud, client, content):
    settings.token_path.write_text(content)
    cloud.login_replies = [(200, FRESH)]
    await data(client, "list_devices")
    assert len(cloud.logins()) == 1
    assert cached(settings) == FRESH


async def test_a_token_cache_others_can_read_is_refused(settings, cloud, client):
    settings.token_path.chmod(0o644)
    text = await error(client, "list_devices")
    assert code_of(text) == "AUTH_NOT_CONFIGURED" and "chmod 600" in text
    assert cloud.sent == []


async def test_a_rejected_token_means_one_sign_in_and_one_retry(settings, cloud, client):
    cloud.valid_tokens = {FRESH_TOKEN}
    cloud.login_replies = [(200, FRESH)]
    await data(client, "list_devices")
    assert len(cloud.logins()) == 1
    first_read = cloud.reads()[0]
    assert first_read.headers["authorization"] == TOKEN
    assert cloud.reads()[1].path == first_read.path  # the same read, retried
    assert cached(settings)["id"] == FRESH_TOKEN


async def test_a_rejected_energy_token_is_handled_the_same_way(cloud, client):
    cloud.energy["Day"] = (200, {"totals": [{"timestamp": "2026-03-10 00:00:00.000000000",
                                             "total": 1, "totalCost": 0.16}]})  # fmt: skip
    await data(client, "list_devices")  # the home is found with the cached token
    cloud.valid_tokens = {FRESH_TOKEN}
    cloud.login_replies = [(200, FRESH)]
    await data(client, "usage", view="day")
    energy = [s for s in cloud.sent if "Energy" in s.path]
    assert [s.query["access_token"] for s in energy] == [TOKEN, FRESH_TOKEN]
    assert all("authorization" not in s.headers for s in energy)


async def test_a_second_rejection_is_an_auth_failure_and_pauses_sign_in(cloud, client, clock):
    cloud.valid_tokens = set()
    cloud.accept_new_tokens = False
    cloud.login_replies = [(200, FRESH)]
    text = await error(client, "list_devices")
    assert code_of(text) == "AUTH_FAILURE" and "15 minutes" in text
    clock.now = NOW + timedelta(minutes=14)
    assert code_of(await error(client, "list_devices")) == "AUTH_FAILURE"
    assert len(cloud.logins()) == 1
    clock.now = NOW + timedelta(minutes=15)
    cloud.accept_new_tokens = True
    cloud.login_replies = [(200, login_response(FRESH_TOKEN, created="2026-03-10T21:35:00.000Z"))]
    await data(client, "list_devices")
    assert len(cloud.logins()) == 2


async def test_a_rejected_fresh_token_is_kept_for_the_requests_it_works_for(
    settings, cloud, client, clock
):
    """#2: one request the token is refused for must not stop every other tool."""
    cloud.refuse_token_for = {"iotWhems"}
    cloud.login_replies = [(200, FRESH)]
    text = await error(client, "list_panels")
    assert code_of(text) == "AUTH_FAILURE" and "15 minutes" in text
    assert "clears by itself" in text
    assert len(cloud.logins()) == 1
    assert cached(settings)["id"] == FRESH_TOKEN  # kept in the cache too
    await data(client, "list_devices")  # the fresh token works for this
    clock.now = NOW + timedelta(minutes=14)
    text = await error(client, "list_panels")
    assert code_of(text) == "AUTH_FAILURE" and "paused for 15 minutes" in text
    await data(client, "what_is_on")
    assert len(cloud.logins()) == 1  # no sign-in during the pause
    assert cached(settings)["id"] == FRESH_TOKEN
    reads = [s.headers["authorization"] for s in cloud.reads()]
    assert reads[-1] == FRESH_TOKEN
    clock.now = NOW + timedelta(minutes=15)
    cloud.refuse_token_for = set()
    cloud.valid_tokens = {TOKEN}  # the kept token has died meanwhile
    cloud.login_replies = [(200, login_response(TOKEN, created="2026-03-10T21:35:00.000Z"))]
    await data(client, "list_panels")  # after the pause, a 401 signs in again
    assert len(cloud.logins()) == 2


def without_cache(settings, cloud, status, payload=None):
    settings.token_path.unlink()
    cloud.login_replies = [(status, payload or {"error": {"statusCode": status}})]


async def test_a_rejected_password_is_not_retried_until_restart(settings, cloud, client):
    without_cache(settings, cloud, 401)
    text = await error(client, "list_devices")
    assert code_of(text) == "AUTH_FAILURE" and "not retried until the server restarts" in text
    assert code_of(await error(client, "what_is_on")) == "AUTH_FAILURE"
    assert len(cloud.logins()) == 1
    assert not settings.token_path.exists()


@pytest.mark.parametrize("status", [400, 406, 408])
async def test_a_two_factor_request_stops_without_sending_a_code(settings, cloud, client, status):
    without_cache(settings, cloud, status)
    text = await error(client, "list_devices")
    assert code_of(text) == "TWO_FACTOR_REQUIRED"
    assert "no code was sent" in text and "does not send codes" in text
    assert "separate sign-in step" in text
    assert code_of(await error(client, "list_devices")) == "TWO_FACTOR_REQUIRED"
    (login,) = cloud.logins()
    assert set(login.body) == {"email", "password"}


async def test_a_locked_account_stops_sign_in(settings, cloud, client):
    without_cache(settings, cloud, 403)
    assert code_of(await error(client, "list_devices")) == "ACCOUNT_LOCKED"
    assert code_of(await error(client, "list_devices")) == "ACCOUNT_LOCKED"
    assert len(cloud.logins()) == 1


async def test_a_rate_limit_pauses_sign_in_for_15_minutes(settings, cloud, client, clock):
    without_cache(settings, cloud, 429)
    assert code_of(await error(client, "list_devices")) == "RATE_LIMITED"
    clock.now = NOW + timedelta(minutes=14)
    assert code_of(await error(client, "list_devices")) == "RATE_LIMITED"
    assert len(cloud.logins()) == 1
    clock.now = NOW + timedelta(minutes=15)
    cloud.login_replies = [(200, FRESH)]
    await data(client, "list_devices")
    assert len(cloud.logins()) == 2


async def test_a_service_error_at_login_is_retried_on_the_next_call(settings, cloud, client):
    without_cache(settings, cloud, 503)
    assert code_of(await error(client, "list_devices")) == "SERVICE_UNAVAILABLE"
    cloud.login_replies = [(200, FRESH)]
    await data(client, "list_devices")
    assert len(cloud.logins()) == 2


async def test_missing_credentials_are_auth_not_configured(settings, cloud, make_server):
    settings.token_path.unlink()
    async with Client(make_server(env={})) as client:
        text = await error(client, "list_devices")
    assert code_of(text) == "AUTH_NOT_CONFIGURED" and "LEVITON_EMAIL" in text
    assert cloud.sent == []


async def test_credentials_are_never_loaded_while_the_cached_token_works(cloud, make_server):
    async with Client(make_server(env={})) as client:
        await data(client, "list_devices")


async def test_concurrent_calls_without_a_token_sign_in_once(settings, cloud, client):
    settings.token_path.unlink()
    cloud.login_replies = [(200, FRESH)]
    results = await asyncio.gather(
        data(client, "list_devices"), data(client, "what_is_on"), data(client, "list_panels")
    )
    assert len(results) == 3
    assert len(cloud.logins()) == 1


# --- finding the home ---------------------------------------------------------------------


async def test_the_home_is_found_through_permissions_and_accounts(cloud, client):
    cloud.permissions.append({"id": 52, "residentialAccountId": ACCOUNT_ID})  # same account twice
    await data(client, "list_devices")
    paths = [s.path for s in cloud.reads()]
    assert paths[:2] == [
        f"/api/Person/{USER_ID}/residentialPermissions",
        f"/api/ResidentialAccounts/{ACCOUNT_ID}/residences",
    ]
    assert paths.count(f"/api/ResidentialAccounts/{ACCOUNT_ID}/residences") == 1


async def test_no_home_is_no_data(cloud, client):
    cloud.residences = []
    text = await error(client, "list_devices")
    assert code_of(text) == "NO_DATA" and "no home" in text


async def test_two_homes_are_unsupported(cloud, client):
    second = dict(cloud.residences[0], id=4102)
    cloud.residences.append(second)
    text = await error(client, "list_devices")
    assert code_of(text) == "UNSUPPORTED" and "exactly one" in text


async def test_a_service_error_on_a_read(cloud, client):
    cloud.overrides[("GET", "/api/Residences/4101/iotSwitches")] = (500, {"error": {}})
    assert code_of(await error(client, "list_devices")) == "SERVICE_UNAVAILABLE"


async def test_reading_secrets_does_not_block_other_work(settings, cloud, make_server):
    """`op read` can take seconds; the server must keep answering meanwhile."""
    settings.token_path.unlink()
    cloud.login_replies = [(200, FRESH)]

    def slow_op(reference: str, token: str | None = None) -> str:
        time.sleep(0.3)
        return {"op://v/i/email": EMAIL, "op://v/i/password": PASSWORD}[reference]

    env = {"LEVITON_EMAIL": "op://v/i/email", "LEVITON_PASSWORD": "op://v/i/password"}
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    running = asyncio.create_task(ticker())
    async with Client(make_server(env=env, op_reader=slow_op)) as client:
        await data(client, "list_devices")
    running.cancel()
    assert ticks >= 20  # the loop kept turning through 0.6 s of `op read`
