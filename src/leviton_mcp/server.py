"""MCP server for the home, over stdio or authenticated HTTP.

This version only reads: it has no tool that can change a device, a circuit or a panel.
"""

from __future__ import annotations

import argparse
import functools
import logging
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from leviton_mcp.brand import Brand
from leviton_mcp.config import Settings
from leviton_mcp.errors import HomeError, translate
from leviton_mcp.redact import install_log_scrubbing, scrub
from leviton_mcp.tools import Reads

_LOGGER = logging.getLogger(__name__)

SERVER_NAME = "leviton"
TRANSPORTS = ("stdio", "http")

INSTRUCTIONS = """\
Read-only access to the lights, fans, appliances and electricity use of the owner's
home, through the My Leviton cloud.

- Every tool is a read. Nothing in the home can be changed in this version.
- Device state is as the cloud last recorded it.
  Offline devices show their last known state.
- Draw is only as recent as each panel's last reported change.
- The `12_months` usage view ends with this month. Whether it covers the calendar
  year or the last 12 months is not confirmed: say so if it matters.
- Circuits that are not metered have no figures of their own: say so, never estimate.
- Room, panel and circuit names must match the lists exactly (case is ignored). On a
  mismatch the error lists the real names: ask the owner which one they meant, and
  never pick a substitute.
- Errors look like `[CODE] message`. `TWO_FACTOR_REQUIRED`, `AUTH_FAILURE` and
  `ACCOUNT_LOCKED` need the owner: tell them, and do not retry.
"""

# Reads of the brand's cloud: no side effects.
_READ = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=True)

RoomName = Annotated[
    str | None, Field(description="A room name from list_devices, case ignored. Omit for all.")
]
PanelName = Annotated[str | None, Field(description="A panel name from list_panels, case ignored.")]
CircuitName = Annotated[
    str | None, Field(description="A circuit name from list_panels, case ignored.")
]


def _guarded[**P, R](fn: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Scrub every result, and convert every failure into ``[CODE] message`` with no
    exception text."""

    @functools.wraps(fn)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        # One line per call and per outcome: the audit trail of what a client did.
        # Arguments are not logged: they hold room, device and circuit names.
        name = fn.__name__
        _LOGGER.info("Tool %s: called", name)
        try:
            result = await fn(*args, **kwargs)
        except Exception as exc:
            error = translate(exc)
            if isinstance(exc, HomeError):
                _LOGGER.info("Tool %s: %s", name, error.code)
            else:
                _LOGGER.error("Tool %s: failed (%s)", name, type(exc).__name__)
            raise ToolError(str(error)) from None
        _LOGGER.info("Tool %s: ok", name)
        return scrub(result)

    return wrapper


def build_server(brand: Brand, settings: Settings, auth: Any = None) -> FastMCP:
    """Build the server over one brand.

    *auth* is the OAuth provider for HTTP mode. stdio has no use for one: its
    security boundary is the process that launched it.
    """

    @asynccontextmanager
    async def lifespan(_: FastMCP) -> AsyncIterator[dict[str, Any]]:
        try:
            yield {}
        finally:
            await brand.close()

    reads = Reads(brand, settings)
    mcp = FastMCP(
        SERVER_NAME,
        instructions=INSTRUCTIONS,
        lifespan=lifespan,
        mask_error_details=True,
        auth=auth,
    )

    @mcp.tool(annotations=_READ)
    @_guarded
    async def list_devices(
        room: RoomName = None,
        kind: Annotated[
            Literal["light", "fan", "appliance", "open_flame_appliance"] | None,
            Field(
                description="Only devices of this kind. `appliance` includes open-flame "
                "appliances; `open_flame_appliance` is only those."
            ),
        ] = None,
    ) -> dict:
        """Every device in the home with its room, kind and state: on or off, a
        dimmable light's brightness (1 to 100) and a fan's speed (low, medium, high,
        max). Also lists the room names. State is what the cloud last recorded;
        offline devices show their last known state."""
        return await reads.list_devices(room, kind)

    @mcp.tool(annotations=_READ)
    @_guarded
    async def what_is_on(room: RoomName = None) -> dict:
        """Only the devices that are on, in the whole home or one room, with the same
        details as list_devices, and how many devices are offline. State is what the
        cloud last recorded."""
        return await reads.what_is_on(room)

    @mcp.tool(annotations=_READ)
    @_guarded
    async def list_panels() -> dict:
        """The electrical panels and their circuits by name and position, showing which
        circuits are metered. Circuits that are not metered have no figures."""
        return await reads.list_panels()

    @mcp.tool(annotations=_READ)
    @_guarded
    async def usage(
        view: Annotated[
            Literal["day", "7_days", "30_days", "12_months"],
            Field(
                description="day: today by hour up to now. 7_days and 30_days: the days "
                "before today. 12_months: up to 12 months by month, ending with this one; "
                "whether that is the calendar year or the last 12 months is not confirmed."
            ),
        ],
        panel: PanelName = None,
        circuit: CircuitName = None,
    ) -> dict:
        """Electricity used (kWh) and what it cost, at the rate saved in the brand's
        app, for the whole home, one panel or one metered circuit. Give neither panel
        nor circuit for the whole home. A circuit name is looked up in every panel, or
        only in `panel` when both are given."""
        return await reads.usage(view, panel, circuit)

    @mcp.tool(annotations=_READ)
    @_guarded
    async def current_draw(panel: PanelName = None, circuit: CircuitName = None) -> dict:
        """Power being drawn now, in watts: the whole home and every metered circuit,
        highest first; or one panel's metered circuits; or one circuit. Two-pole
        circuits also show each leg. Only as recent as each panel's last reported
        change."""
        return await reads.current_draw(panel, circuit)

    return mcp


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="leviton-mcp", description=__doc__)
    parser.add_argument(
        "--transport",
        choices=TRANSPORTS,
        default=None,
        help="stdio for a local client (default); http for remote clients through a tunnel. "
        "Overrides LEVITON_MCP_TRANSPORT.",
    )
    args = parser.parse_args(argv)
    # argparse does not check a default against `choices`, so the setting is checked here:
    # a typo must not fall through to HTTP mode.
    transport = args.transport or os.environ.get("LEVITON_MCP_TRANSPORT", "stdio")

    install_log_scrubbing()
    # stdout carries the MCP protocol on stdio, so logs go to stderr.
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    # The HTTP library logs full request URLs, and the energy URLs carry the token.
    for name in ("httpx2", "httpcore2", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)

    from leviton_mcp.leviton import connect

    if transport not in TRANSPORTS:
        _LOGGER.error("LEVITON_MCP_TRANSPORT must be stdio or http.")
        raise SystemExit(2)
    try:
        settings = Settings.from_env()
    except HomeError as exc:
        _LOGGER.error("%s", exc)
        raise SystemExit(2) from None
    _LOGGER.info("Transport %s. Reads only.", transport)
    if transport == "stdio":
        build_server(connect(settings), settings).run(transport="stdio", show_banner=False)
        return

    from leviton_mcp import http  # imported late: stdio never needs the OAuth stack

    try:
        auth = http.load_auth(settings)  # raises rather than serve unprotected
    except HomeError as exc:
        _LOGGER.error("%s", exc)
        raise SystemExit(2) from None
    http.run_http(build_server(connect(settings), settings, auth), settings)


if __name__ == "__main__":
    main()
