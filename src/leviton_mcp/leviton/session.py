"""The My Leviton session: sign-in, the token cache, and signing in again.

- Sign-in happens on first use, not at start-up, so the server starts offline.
- The token cache is the whole login response, in ``token.json`` in the state
  directory: the same file and format the research probe writes. A cached token is
  used until one hour before ``created`` + ``ttl``; without those fields, until it is
  rejected. A cache that cannot be parsed is ignored and replaced at the next sign-in.
- A read answered 401 means the token was rejected: the cache is deleted, the server
  signs in once and retries that read once.
- If that retry is rejected too, the fresh token is kept (in memory and in the cache)
  and sign-in pauses for 15 minutes. During the pause a read answered 401 fails on
  its own, without a sign-in and without discarding the token, so the requests the
  token works for keep working.
- A rejected password, a two-factor request or a locked account stops all further
  sign-in until the server restarts: each attempt could lock the account or make
  Leviton send the owner another code. A rate limit stops sign-in for 15 minutes.
- A read answered 502, 503 or 504 (a passing failure of the cloud) is sent once more
  after a short pause. Nothing else is retried that way: not a timeout, a connection
  failure or any other status, and never the login or a command request.
- A command request (to a switch or a circuit) is sent once: never retried, and a 401
  on it neither signs in nor discards the token.
- This server never sends a two-factor code.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from leviton_mcp import errors
from leviton_mcp.brand import FOR_RECORDER
from leviton_mcp.config import Settings
from leviton_mcp.errors import HomeError
from leviton_mcp.leviton.client import LevitonHttp, Reply, check_allowed
from leviton_mcp.private_files import read_private_file, write_private_file
from leviton_mcp.redact import register_secret
from leviton_mcp.secret_sources import resolve_secrets
from leviton_mcp.times import Clock

_LOGGER = logging.getLogger(__name__)

ENV_EMAIL = "LEVITON_EMAIL"
ENV_PASSWORD = "LEVITON_PASSWORD"  # noqa: S105 (variable name, not a secret)
SECRET_KEYS = (ENV_EMAIL, ENV_PASSWORD)

EXPIRY_MARGIN = timedelta(hours=1)
RATE_LIMIT_PAUSE = timedelta(minutes=15)
RETRY_PAUSE = 1.0  # seconds before a read answered with a passing server error is sent again
# After any failed sign-in, the recorder causes no other for this long (tool calls may).
SIGN_IN_RETRY = 15 * 60.0  # seconds, on a monotonic clock
PASSING_FAILURES = frozenset({502, 503, 504})

_NOT_RETRIED = "Sign-in is not retried until the server restarts."
TWO_FACTOR_MESSAGE = (
    "My Leviton asked for a two-factor code. This server does not send codes, and no "
    "code was sent. Signing in with two-factor needs the separate sign-in step, which "
    f"is not built yet. {_NOT_RETRIED}"
)


@dataclass(frozen=True)
class Credentials:
    email: str = field(repr=False)
    password: str = field(repr=False)

    def __repr__(self) -> str:  # never let a stray log or traceback print these
        return "Credentials(***)"


def load_credentials(
    settings: Settings,
    env: Mapping[str, str] | None,
    op_reader: Callable[[str, str | None], str],
) -> Credentials:
    resolved = resolve_secrets(settings, SECRET_KEYS, SECRET_KEYS, env, op_reader)
    register_secret(resolved[ENV_EMAIL])
    register_secret(resolved[ENV_PASSWORD])
    return Credentials(resolved[ENV_EMAIL], resolved[ENV_PASSWORD])


@dataclass(frozen=True)
class _Token:
    value: str = field(repr=False)
    user_id: str
    usable_until: datetime | None  # None: use until rejected
    # The whole login response: the token cache's format, and where the email comes from.
    response: Mapping[str, Any] = field(repr=False, default_factory=dict)


def _register(token: _Token) -> None:
    """Scrub the token, and the email the login response carries, from all output."""
    register_secret(token.value)
    user = token.response.get("user")
    if isinstance(user, Mapping) and isinstance(user.get("email"), str):
        register_secret(user["email"])


def _parse_token(data: Any) -> _Token | None:
    if not isinstance(data, dict):
        return None
    value, user_id = data.get("id"), data.get("userId")
    if not (isinstance(value, str) and value and isinstance(user_id, str) and user_id):
        return None
    usable_until = None
    try:
        created = datetime.fromisoformat(str(data["created"]).replace("Z", "+00:00"))
        if created.tzinfo is not None:
            usable_until = created + timedelta(seconds=int(data["ttl"])) - EXPIRY_MARGIN
    except KeyError, TypeError, ValueError, OverflowError:
        usable_until = None
    return _Token(value, user_id, usable_until, data)


def _login_error(status: int) -> tuple[HomeError, timedelta | None]:
    """The error for a refused login, and how long to wait before trying again
    (None: not until restart)."""
    if status == 401:
        message = f"My Leviton rejected the email or password. {_NOT_RETRIED}"
        return HomeError(errors.AUTH_FAILURE, message), None
    if status in (400, 406, 408):
        return HomeError(errors.TWO_FACTOR_REQUIRED, TWO_FACTOR_MESSAGE), None
    if status == 403:
        message = f"My Leviton reports the account is locked. {_NOT_RETRIED}"
        return HomeError(errors.ACCOUNT_LOCKED, message), None
    if status == 429:
        message = "My Leviton is limiting sign-in attempts. Not trying again for 15 minutes."
        return HomeError(errors.RATE_LIMITED, message), RATE_LIMIT_PAUSE
    raise HomeError(errors.SERVICE_UNAVAILABLE, "My Leviton could not sign in right now.")


def _switch_path(switch_id: str) -> str:
    return f"/IotSwitches/{switch_id}"


def _circuit_path(circuit_id: str) -> str:
    return f"/ResidentialBreakers/{circuit_id}"


class MyLevitonSession:
    def __init__(
        self,
        settings: Settings,
        http: LevitonHttp,
        clock: Clock,
        credentials: Callable[[], Credentials],
        *,
        retry_pause: float = RETRY_PAUSE,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._monotonic = monotonic
        self._retry_pause = retry_pause
        self._http = http
        self._clock = clock
        self._credentials = credentials
        self._token: _Token | None = None
        self._loaded = False
        self._lock = asyncio.Lock()
        self._blocked: HomeError | None = None
        self._blocked_until: datetime | None = None  # None with _blocked: until restart
        self._token_rejected = False  # the pause is for a fresh token that was rejected
        self._sign_in_failed_at: float | None = None  # monotonic

    async def user_id(self) -> str:
        return (await self._current()).user_id

    async def get(
        self,
        path: str,
        query: Mapping[str, str] | None = None,
        *,
        token_in_query: bool = False,
    ) -> Reply:
        """Send a confirmed GET with the token, signing in again once if it is rejected.

        Returns the reply for any status but 401; the caller decides what it means.
        """
        token = await self._current()
        reply = await self._send(path, query, token.value, token_in_query)
        if reply.status != 401:
            return reply
        if self._paused_after_rejection():
            # Keep the token: it still works for other requests, and discarding it
            # would mean a sign-in on the next call, which the pause is there to stop.
            raise HomeError(
                errors.AUTH_FAILURE,
                "My Leviton rejected the token for this request. A token was rejected "
                "straight after signing in, so sign-in is paused for 15 minutes; this "
                "clears by itself.",
            )
        _LOGGER.info("My Leviton rejected the token; signing in again")
        await self._discard(token)
        token = await self._current()
        reply = await self._send(path, query, token.value, token_in_query)
        if reply.status == 401:
            # The login worked but its token did not. Signing in again at once would
            # only repeat that, so pause as for a rate limit; a restart is not needed.
            # The fresh token is kept: requests it works for go on working.
            error = HomeError(
                errors.AUTH_FAILURE,
                "My Leviton rejected a token straight after signing in. "
                "Sign-in is paused for 15 minutes; this clears by itself.",
            )
            self._blocked, self._blocked_until = error, self._clock() + RATE_LIMIT_PAUSE
            self._token_rejected = True
            raise error
        return reply

    def _paused_after_rejection(self) -> bool:
        return (
            self._token_rejected
            and self._blocked_until is not None
            and self._clock() < self._blocked_until
        )

    def sign_in_wait(self) -> float:
        """Seconds left of the 15 minutes after the last sign-in attempt, when it failed
        (whatever the reason); 0 after a success or before any attempt. The recorder waits
        for it, and a call made for the recorder never signs in before it is over."""
        if self._sign_in_failed_at is None:
            return 0.0
        return max(0.0, self._sign_in_failed_at + SIGN_IN_RETRY - self._monotonic())

    async def live_sign_in(self) -> tuple[str, Mapping[str, Any]]:
        """The current token and the whole login response it came with: the live
        connection signs in with the response. Signs in only when the token is missing
        or due, as any read would."""
        token = await self._current()
        return token.value, token.response

    async def command_token(self) -> str:
        """The token for one command request, obtained as its own step: it may sign in,
        as any call may, so a failure here means the request was never sent."""
        return (await self._current()).value

    def check_command(self, switch_id: str, body: Mapping[str, Any]) -> None:
        """Raise ``INTERNAL`` unless the client would send this command request: the
        same check ``send_command`` makes, run on its own before anything counts."""
        check_allowed("PATCH", _switch_path(switch_id), {}, body)

    async def send_command(
        self, switch_id: str, body: Mapping[str, Any], token: str, time_limit: float
    ) -> Reply:
        """Send one confirmed switch PATCH, once, with *token*. The reply is returned for
        any status: a 401 here does not sign in, does not discard the token and is not
        retried, because a command must never be sent twice."""
        return await self._http.send(
            "PATCH",
            _switch_path(switch_id),
            token=token,
            body=body,
            time_limit=time_limit,
        )

    def check_circuit_request(self, circuit_id: str, body: Mapping[str, Any]) -> None:
        """Raise ``INTERNAL`` unless the client would send this circuit request: the same
        check ``send_circuit_request`` makes, run on its own before anything counts."""
        check_allowed("PATCH", _circuit_path(circuit_id), {}, body)

    async def send_circuit_request(
        self, circuit_id: str, body: Mapping[str, Any], token: str, time_limit: float
    ) -> Reply:
        """Send one confirmed circuit PATCH, once, with *token*, as ``send_command``: a 401
        here does not sign in, does not discard the token and is not retried."""
        return await self._http.send(
            "PATCH",
            _circuit_path(circuit_id),
            token=token,
            body=body,
            time_limit=time_limit,
        )

    async def _send(
        self, path: str, query: Mapping[str, str] | None, token: str, token_in_query: bool
    ) -> Reply:
        """Send one GET, and once more after a pause if it was answered with a passing
        server error. Two such answers in a row are ``SERVICE_UNAVAILABLE``."""
        reply = await self._send_once(path, query, token, token_in_query)
        if reply.status not in PASSING_FAILURES:
            return reply
        # The status only: paths hold IDs, and energy queries hold the token.
        _LOGGER.warning("My Leviton answered HTTP %d; sending the read once more", reply.status)
        await asyncio.sleep(self._retry_pause)
        reply = await self._send_once(path, query, token, token_in_query)
        if reply.status in PASSING_FAILURES:
            raise HomeError(
                errors.SERVICE_UNAVAILABLE,
                "My Leviton answered with a server error twice. This usually passes within "
                "a minute or two.",
            )
        return reply

    async def _send_once(
        self, path: str, query: Mapping[str, str] | None, token: str, token_in_query: bool
    ) -> Reply:
        if token_in_query:
            return await self._http.send(
                "GET", path, query={**(query or {}), "access_token": token}
            )
        return await self._http.send("GET", path, query=query, token=token)

    async def _current(self) -> _Token:
        async with self._lock:
            if not self._loaded:
                self._token = self._read_cache()
                self._loaded = True
            token = self._token
            if token is not None and (
                token.usable_until is None or self._clock() < token.usable_until
            ):
                return token
            # Checked under the lock: two recorder calls that both found no recent failure
            # must not sign in one after the other.
            if FOR_RECORDER.get() and self.sign_in_wait() > 0:
                raise HomeError(
                    errors.SERVICE_UNAVAILABLE,
                    "A sign-in failed lately; the recorder does not sign in again yet.",
                )
            self._token = await self._sign_in()
            return self._token

    async def _discard(self, rejected: _Token) -> None:
        async with self._lock:
            if self._token is not None and self._token.value == rejected.value:
                self._token = None
                self._settings.token_path.unlink(missing_ok=True)

    def _read_cache(self) -> _Token | None:
        text = read_private_file(self._settings.token_path, "Token cache")
        if text is None:
            return None
        try:
            token = _parse_token(json.loads(text))
        except ValueError:
            token = None
        if token is None:
            _LOGGER.warning("The token cache could not be read; it will be replaced")
            return None
        _register(token)
        return token

    async def _sign_in(self) -> _Token:
        try:
            token = await self._sign_in_once()
        except BaseException:
            self._sign_in_failed_at = self._monotonic()
            raise
        self._sign_in_failed_at = None
        return token

    async def _sign_in_once(self) -> _Token:
        if self._blocked is not None:
            if self._blocked_until is None or self._clock() < self._blocked_until:
                raise self._blocked
            self._blocked = self._blocked_until = None
            self._token_rejected = False
        # Reading secrets may run `op read` for many seconds: keep the event loop free.
        credentials = await asyncio.to_thread(self._credentials)
        _LOGGER.info("Signing in to My Leviton")
        reply = await self._http.send(
            "POST",
            "/Person/login",
            query={"include": "user"},
            body={"email": credentials.email, "password": credentials.password},
        )
        if reply.status != 200:
            error, pause = _login_error(reply.status)
            _LOGGER.warning("My Leviton sign-in refused: %s (HTTP %d)", error.code, reply.status)
            self._blocked = error
            self._blocked_until = None if pause is None else self._clock() + pause
            self._token_rejected = False
            raise error
        token = _parse_token(reply.body)
        if token is None:
            raise HomeError(
                errors.SERVICE_UNAVAILABLE,
                "My Leviton gave a sign-in answer this server does not understand.",
            )
        if token.usable_until is not None and token.usable_until <= self._clock():
            # A token just issued that already looks expired means the clocks disagree.
            # Use it until it is rejected rather than signing in on every request.
            token = _Token(token.value, token.user_id, None, token.response)
        _register(token)
        write_private_file(self._settings.token_path, json.dumps(reply.body))
        return token
