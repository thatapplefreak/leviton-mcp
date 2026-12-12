"""The HTTP client for My Leviton. It can send only the confirmed requests.

Every request is checked against the list below before it is handed to the
transport, and anything else is refused without touching the network. The list
holds only requests marked confirmed (✅) in ``research/API.md``: the one login
POST, a handful of GETs, and one write: a PATCH of one switch with exactly one of
three single-field bodies. No other model can be patched, so this client cannot
switch a circuit, trip a breaker or put a panel into live mode.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx2

from leviton_mcp import errors
from leviton_mcp.errors import HomeError

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://my.leviton.com/api"
TIMEOUT_SECONDS = 30.0
# The same headers the confirmed probe calls sent.
_HEADERS = {"Accept": "application/json", "User-Agent": "Mozilla/5.0"}

_ID = r"[A-Za-z0-9_-]+"
_SWITCH_ID = r"[0-9]+"  # switch IDs are numbers


@dataclass(frozen=True)
class _Allowed:
    method: str
    path: re.Pattern[str]
    query: frozenset[str]  # exactly these query parameters


def _allow(method: str, path: str, *query: str) -> _Allowed:
    return _Allowed(method, re.compile(path), frozenset(query))


def _energy(view: str, date_parameter: str) -> _Allowed:
    return _allow(
        "GET",
        rf"/Residences/getAllEnergyConsumptionFor{view}",
        "id",
        date_parameter,
        "timezone",
        "access_token",
    )


ALLOWED = (
    _allow("POST", r"/Person/login", "include"),
    _allow("GET", rf"/Person/{_ID}/residentialPermissions"),
    _allow("GET", rf"/ResidentialAccounts/{_ID}/residences"),
    _allow("GET", rf"/Residences/{_ID}/iotSwitches"),
    _allow("GET", rf"/Residences/{_ID}/residentialRooms"),
    _allow("GET", rf"/Residences/{_ID}/iotWhems"),
    _allow("GET", rf"/IotWhems/{_ID}/residentialBreakers"),
    _allow("GET", rf"/IotWhems/{_ID}/iotCts"),
    _energy("Day", "startDay"),
    _energy("Week", "startDay"),
    _energy("Month", "billingDayInMonth"),
    _energy("Year", "billingDayInEndMonth"),
    _allow("PATCH", rf"/IotSwitches/{_SWITCH_ID}"),
)
_LOGIN_QUERY = {"include": "user"}
_LOGIN_BODY_KEYS = frozenset({"email", "password"})
MIN_BRIGHTNESS, MAX_BRIGHTNESS = 1, 100


# Failures that happen before any byte of the request is written: making the
# connection, waiting for one from the pool, or a request that cannot be sent at all.
_NOTHING_WRITTEN = (
    httpx2.ConnectError,
    httpx2.ConnectTimeout,
    httpx2.PoolTimeout,
    httpx2.UnsupportedProtocol,
)


class NotSent(HomeError):
    """The request never left this machine: nothing was written to the network, so the
    cloud cannot have applied it."""


@dataclass(frozen=True)
class Reply:
    status: int
    body: Any  # parsed JSON, or None when the answer was not JSON


def _refuse(method: str, path: str) -> HomeError:
    # The path can hold IDs; only the method reaches the log.
    _LOGGER.error("Refused to send an unconfirmed %s request", method)
    return HomeError(
        errors.INTERNAL, "The server refused to send a request that is not on its confirmed list."
    )


def check_allowed(
    method: str, path: str, query: Mapping[str, str], body: Mapping[str, Any] | None
) -> None:
    """Raise unless this exact request shape is on the confirmed list."""
    rule = next(
        (r for r in ALLOWED if r.method == method and r.path.fullmatch(path)),
        None,
    )
    if rule is None or set(query) != rule.query:
        raise _refuse(method, path)
    if method == "POST":
        if dict(query) != _LOGIN_QUERY or body is None or set(body) != _LOGIN_BODY_KEYS:
            raise _refuse(method, path)
    elif method == "PATCH":
        if not _confirmed_switch_body(body):
            raise _refuse(method, path)
    elif body is not None:
        raise _refuse(method, path)


def _confirmed_switch_body(body: Mapping[str, Any] | None) -> bool:
    """Exactly one field: power ON or OFF, or a whole-number brightness from 1 to 100."""
    if body is None or len(body) != 1:
        return False
    ((field, value),) = body.items()
    if field == "power":
        return isinstance(value, str) and value in ("ON", "OFF")
    if field == "brightness":
        return type(value) is int and MIN_BRIGHTNESS <= value <= MAX_BRIGHTNESS
    return False


class LevitonHttp:
    """Sends confirmed requests to My Leviton and returns status and parsed JSON."""

    def __init__(self, transport: httpx2.AsyncBaseTransport | None = None) -> None:
        self._client = httpx2.AsyncClient(
            base_url=BASE_URL,
            transport=transport,
            timeout=TIMEOUT_SECONDS,
            follow_redirects=False,
            trust_env=False,
        )

    async def send(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        token: str | None = None,
        body: Mapping[str, Any] | None = None,
        time_limit: float | None = None,
    ) -> Reply:
        """Send one request. *time_limit*, in seconds, replaces the default for this
        request only. Waiting for a pooled connection and each stage of connecting (TCP,
        then TLS) get a quarter of it each, so a cloud that cannot be reached is reported
        as such well before the limit, and is told apart from one that does not answer.

        Raises ``NotSent`` when nothing was written, and otherwise ``TIMEOUT`` or
        ``SERVICE_UNAVAILABLE`` when the request may have reached the cloud.
        """
        query = dict(query or {})
        check_allowed(method, path, query, body)
        headers = dict(_HEADERS)
        if token is not None:
            headers["Authorization"] = token  # the raw token, no "Bearer"
        try:
            response = await self._client.request(
                method,
                path,
                params=query or None,
                headers=headers,
                json=body,
                timeout=_timeout(time_limit),
            )
        except _NOTHING_WRITTEN as exc:
            _LOGGER.warning("My Leviton could not be reached (%s)", type(exc).__name__)
            code = (
                errors.TIMEOUT
                if isinstance(exc, httpx2.TimeoutException)
                else (errors.SERVICE_UNAVAILABLE)
            )
            raise NotSent(code, "My Leviton could not be reached.") from None
        except httpx2.TimeoutException:
            raise HomeError(errors.TIMEOUT, "My Leviton did not answer in time.") from None
        except httpx2.HTTPError as exc:
            _LOGGER.warning("My Leviton could not be reached (%s)", type(exc).__name__)
            raise HomeError(
                errors.SERVICE_UNAVAILABLE, "My Leviton could not be reached."
            ) from None
        try:
            parsed = response.json() if response.content else None
        except ValueError:
            parsed = None
        return Reply(response.status_code, parsed)

    async def close(self) -> None:
        await self._client.aclose()


def _timeout(time_limit: float | None) -> httpx2.Timeout:
    if time_limit is None:
        return httpx2.Timeout(TIMEOUT_SECONDS)
    return httpx2.Timeout(time_limit, connect=time_limit / 4, pool=time_limit / 4)
