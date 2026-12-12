"""My Leviton: the only brand implementation. Nothing outside this package knows Leviton."""

from __future__ import annotations

from collections.abc import Callable, Mapping

import httpx2

from leviton_mcp.config import Settings
from leviton_mcp.leviton.adapter import MyLeviton
from leviton_mcp.leviton.client import LevitonHttp
from leviton_mcp.leviton.session import MyLevitonSession, load_credentials
from leviton_mcp.secret_sources import op_read
from leviton_mcp.times import Clock, utc_now


def connect(
    settings: Settings,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
    clock: Clock = utc_now,
    env: Mapping[str, str] | None = None,
    op_reader: Callable[[str, str | None], str] = op_read,
) -> MyLeviton:
    """The brand for this home. Nothing is sent until the first read.

    Credentials are loaded only when a sign-in is needed, so a valid cached token
    means the secrets are never touched.
    """
    http = LevitonHttp(transport)
    session = MyLevitonSession(
        settings, http, clock, lambda: load_credentials(settings, env, op_reader)
    )
    return MyLeviton(session, http, clock)
