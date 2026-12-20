"""MCP server for the home, over stdio or authenticated HTTP, and the recorder.

Seven tools read and seven change things: commands for lights, fans and appliances, the
kind override, and two tools that switch one named metered circuit off or on, each with
exactly one confirmed request and then a bounded watch for the panel's report. Nothing is
ever sent to a panel's hub.

The HTTP service records the history (when it holds the recorder lock), and so does the
``record`` mode, which serves no tools and opens no listener. A stdio process never
records and never opens a websocket.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import logging
import os
import signal
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

import fastmcp
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.utilities.logging import configure_logging as configure_fastmcp_logging
from mcp.types import ToolAnnotations
from pydantic import Field, WithJsonSchema

from leviton_mcp.brand import Brand
from leviton_mcp.circuit_commands import CircuitCommands
from leviton_mcp.command_cap import CommandCap
from leviton_mcp.commands import Commands
from leviton_mcp.config import Settings
from leviton_mcp.errors import HomeError, translate
from leviton_mcp.history_tools import DEFAULT_LIMIT, MAX_LIMIT, HistoryTools
from leviton_mcp.kind_tool import KindTool
from leviton_mcp.recorder import Monotonic, Recorder, RecorderTimings, Sleep, stop_recorder
from leviton_mcp.redact import install_log_scrubbing, scrub
from leviton_mcp.times import Clock, utc_now
from leviton_mcp.tools import Reads

_LOGGER = logging.getLogger(__name__)

SERVER_NAME = "leviton"
TRANSPORTS = ("stdio", "http", "record")

INSTRUCTIONS = """\
Access to the lights, fans, appliances and electricity use of the owner's home,
through the My Leviton cloud.

- Seven tools read and seven change things. `turn_on`, `turn_off`, `set_brightness`
  and `set_speed` act on real devices in the owner's home: only send a command the
  owner asked for in this conversation, once.
- A target is one device by name (with its room if two share a name), or one kind
  (`light`, `fan`, `appliance`, `open_flame_appliance`) in a room or the whole home.
  `appliance` includes open-flame appliances; `light` never includes an appliance.
- Names must match the lists exactly (case is ignored). On a mismatch the error lists
  the real names: ask the owner which one they meant, and never pick a substitute.
- A `flame_warning` must always be passed on to the owner.
- Commands return as soon as the cloud answers. `accepted` means the cloud accepted
  the command and `recorded` is what the cloud now records; neither shows that the
  device itself changed, and `list_devices` shows the same record. Report it to the
  owner as accepted by the cloud, not as a change to the device; if the owner needs
  to be sure, they can check the device.
- `same_state`: the cloud already recorded that state before the command; the
  request was still sent.
- `unknown`: whether the command was applied is not known. Read the device's state
  with `list_devices` before sending another command, and tell the owner.
- `failed`: the cloud refused. `not_sent`, `refused_offline`, `skipped`: nothing was
  sent to that device. `could_not_connect`: the cloud could not be reached, nothing
  changed.
- Never resend a command on your own, whatever the outcome.
- An error from a command tool means nothing was sent: once anything has been sent,
  a command always returns a result.
- `COMMAND_LIMIT` means a runaway loop was suspected and nothing was sent: stop and
  tell the owner.
- `set_device_kind` changes which kind a device counts as; use it only when the owner
  asks.
- `history` lists recorded changes and the monitoring windows for the period. Changes
  during a gap are missing: say so, and never say nothing happened when part of the
  period was not monitored. Pass `source`/`via` on as described by the result's notes.
- `occupancy` gives each occupancy-reporting device's room as occupied or empty, as the
  cloud last recorded it.
- Device state is as the cloud last recorded it.
  Offline devices show their last known state.
- Draw is only as recent as each panel's last reported change.
- The `12_months` usage view ends with this month. Whether it covers the calendar
  year or the last 12 months is not confirmed: say so if it matters.
- Circuits that are not metered have no figures of their own: say so, never estimate.
- Errors look like `[CODE] message`. `TWO_FACTOR_REQUIRED` and `ACCOUNT_LOCKED` need
  the owner: tell them, and do not retry. `AUTH_FAILURE` after the password was
  rejected also needs the owner (sign-in is not retried until the server restarts).
  `AUTH_FAILURE` after a fresh token was rejected, and `RATE_LIMITED`, clear by
  themselves after 15 minutes: tell the owner, and do not retry before then.
- `SERVICE_UNAVAILABLE` after "a server error twice" is usually brief: tell the
  owner; a read may be tried again later.
- `switch_off_circuit` and `switch_on_circuit` switch one metered circuit in the owner's
  electrical panel, by its name from `list_panels` (with its panel if two panels share
  the name). Only send one when the owner asked for that circuit in this conversation,
  once. Nothing switches several circuits or a whole panel.
- Always pass on a `switch_off_warning`. A circuit switched off this way still looks on
  at its handle in the panel: never describe it as safe to work on.
- Switching off the circuit that feeds this server, the home's internet connection or
  the panel's link to the cloud would leave the server unable to switch it back on. The
  server does not know what a circuit feeds and does not refuse: mention it to the
  owner when it may apply.
- `reported`: the panel itself reported the new state. `accepted`: the cloud accepted
  the request but the panel had not reported the new state, or reported another; say
  exactly that. `unknown`, `failed` and `not_sent` mean what they mean for devices.
- A circuit that is `off_at_panel` or `tripped` can only be switched on or reset at the
  panel by a person.
- Circuit states in `list_panels`: `on`, `remotely_off`, `off_at_panel`, `tripped`,
  `not_reporting`, `unknown` (see `state_note`).
- Never resend a circuit command on your own, whatever the outcome.
"""

# Reads of the brand's cloud: no side effects.
_READ = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=True)
# Commands: every change can be undone by the opposite command, so not destructive; not
# idempotent, to discourage clients from repeating a call on their own.
_COMMAND = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True
)
# Circuit commands: a switch-off may not be reversible remotely (it can cut this server
# off) and a switch-on re-energises whatever is on the circuit, so both are destructive.
_CIRCUIT = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True
)
# The history: reads files on the host only, never the cloud.
_HISTORY = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
# The kind override: changes a file on the host, and reads the cloud to check the name.
_KIND = ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=True
)

RoomName = Annotated[
    str | None, Field(description="A room name from list_devices, case ignored. Omit for all.")
]
PanelName = Annotated[str | None, Field(description="A panel name from list_panels, case ignored.")]
CircuitName = Annotated[
    str | None, Field(description="A circuit name from list_panels, case ignored.")
]
DeviceName = Annotated[
    str | None,
    Field(description="One device, by its name from list_devices, case ignored."),
]
SwitchedCircuit = Annotated[
    str, Field(description="One circuit, by its name from list_panels, case ignored.")
]
SwitchedPanel = Annotated[
    str | None,
    Field(
        description="The panel the circuit is in, case ignored; needed only when two panels "
        "have a circuit of that name."
    ),
]
TargetRoom = Annotated[
    str | None,
    Field(
        description="A room name from list_devices, case ignored. With `device`: the room "
        "of that device, to tell apart two devices with the same name. With `kind`: only "
        "that room; omit for the whole home."
    ),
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
        detail = getattr(result, "log_detail", "")
        if detail:  # a command: counts of each outcome, never names
            _LOGGER.info("Tool %s: ok (%s)", name, detail)
        else:
            _LOGGER.info("Tool %s: ok", name)
        return scrub(result)

    return wrapper


def build_server(
    brand: Brand,
    settings: Settings,
    auth: Any = None,
    *,
    clock: Clock = utc_now,
    recording: bool = False,
    sleep: Sleep = asyncio.sleep,
    recorder_timings: RecorderTimings | None = None,
    monotonic: Monotonic = time.monotonic,
) -> FastMCP:
    """Build the server over one brand.

    *auth* is the OAuth provider for HTTP mode. stdio has no use for one: its
    security boundary is the process that launched it. *clock* times the command cap,
    the history and the command journal.

    With *recording* (the HTTP service), the server records the history while it runs,
    if no other process holds the recorder lock. Without it (stdio), nothing in the
    server opens a live connection. *sleep*, *recorder_timings* and *monotonic* are for
    tests.
    """
    timings = recorder_timings or RecorderTimings()
    recorder = (
        Recorder(brand, settings, clock, sleep=sleep, timings=timings, monotonic=monotonic)
        if recording
        else None
    )

    @asynccontextmanager
    async def lifespan(_: FastMCP) -> AsyncIterator[dict[str, Any]]:
        task = None
        if recorder is not None:
            task = asyncio.create_task(recorder.run(), name="recorder")
        try:
            yield {}
        finally:
            try:
                if task is not None:
                    await stop_recorder(task, timings.stop)
            finally:
                await brand.close()

    reads = Reads(brand, settings)
    # One lock and one cap for every command, device or circuit.
    command_lock, cap = asyncio.Lock(), CommandCap(clock)
    commands = Commands(brand, settings, clock, lock=command_lock, cap=cap)
    circuits = CircuitCommands(brand, command_lock, cap)
    kinds = KindTool(brand, settings)
    history_tools = HistoryTools(brand, settings, clock, recorder)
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
        max), also while it is off: that is the speed turn_on uses. Also lists the room
        names. State is what the cloud last recorded; offline devices show their last
        known state."""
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
        circuits are metered. Circuits that are not metered have no figures. For metered
        circuits, whether each is on, remotely off, off at the panel or tripped, and
        whether it can be switched remotely now."""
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

    @mcp.tool(annotations=_HISTORY)
    @_guarded
    async def history(
        device: DeviceName = None,
        room: Annotated[
            str | None,
            Field(
                description="A room name, case ignored. With `device`: the room of that "
                "device, to tell apart two devices with the same name."
            ),
        ] = None,
        kind: Annotated[
            Literal["light", "fan", "appliance", "open_flame_appliance"] | None,
            Field(
                description="Only devices of this kind, as they count now. `appliance` "
                "includes open-flame appliances. Not with `device`."
            ),
        ] = None,
        changes: Annotated[
            Literal["all", "state", "occupancy"],
            Field(
                description="state: on, off, brightness and speed. occupancy: a room "
                "becoming occupied or empty. all: both."
            ),
        ] = "all",
        since: Annotated[
            str | None,
            Field(
                description="ISO 8601 date-time; without an offset, the home's local time. "
                "Default: 24 hours before `until`. At most 90 days back."
            ),
        ] = None,
        until: Annotated[
            str | None,
            Field(description="ISO 8601 date-time, as `since`. Default: now."),
        ] = None,
        limit: Annotated[
            int, Field(ge=1, le=MAX_LIMIT, description="At most this many changes, newest first.")
        ] = DEFAULT_LIMIT,
    ) -> dict:
        """Changes this machine recorded: a device going on or off, a new brightness or
        speed, a room becoming occupied or empty, newest first, with where each came from
        as far as is known. It reads what this machine recorded and never contacts the
        cloud. It also lists the monitoring windows and the gaps between them for the
        period: changes during a gap are missing, so never say nothing happened when part
        of the period was not monitored. Times are the home's local time."""
        return await history_tools.history(device, room, kind, changes, since, until, limit)

    @mcp.tool(annotations=_READ)
    @_guarded
    async def occupancy(room: RoomName = None) -> dict:
        """Whether each device that reports occupancy detects someone in its room:
        occupied or empty, as the cloud last recorded it, and since when if the history
        shows it. Says so when no device reports occupancy."""
        return await history_tools.occupancy(room)

    @mcp.tool(annotations=_COMMAND)
    @_guarded
    async def turn_on(
        device: DeviceName = None,
        room: TargetRoom = None,
        kind: Annotated[
            Literal["light", "fan", "appliance", "open_flame_appliance"] | None,
            Field(
                description="Every device of this kind. `appliance` includes open-flame "
                "appliances; `light` never includes an appliance."
            ),
        ] = None,
    ) -> dict:
        """Turns on one device, or every device of one kind in a room or the home.
        A fan comes on at its last speed. Turning on an open-flame appliance returns a
        flame warning that you must pass on to the owner. Returns as soon as the cloud
        answers: each device's outcome says whether the cloud accepted the command and
        what the cloud now records, never whether the device itself changed."""
        return await commands.turn_on(device, room, kind)

    @mcp.tool(annotations=_COMMAND)
    @_guarded
    async def turn_off(
        device: DeviceName = None,
        room: TargetRoom = None,
        kind: Annotated[
            Literal["light", "fan", "appliance", "open_flame_appliance"] | None,
            Field(
                description="Every device of this kind. `appliance` includes open-flame "
                "appliances; `light` never includes an appliance."
            ),
        ] = None,
    ) -> dict:
        """Turns off one device, or every device of one kind in a room or the home.
        Returns as soon as the cloud answers: each device's outcome says whether the
        cloud accepted the command and what the cloud now records, never whether the
        device itself changed."""
        return await commands.turn_off(device, room, kind)

    @mcp.tool(annotations=_COMMAND)
    @_guarded
    async def set_brightness(
        brightness: Annotated[
            Any,
            WithJsonSchema(
                {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "description": "1 to 100, as the brand's app shows it.",
                }
            ),
        ],
        device: DeviceName = None,
        room: TargetRoom = None,
        kind: Annotated[
            Literal["light"] | None, Field(description="Every light, in a room or the home.")
        ] = None,
    ) -> dict:
        """Sets the brightness of a dimmable light, or of the lights in a room or the
        home. A value outside a light's own range is set to the nearest allowed value,
        and the result says what was set. A light that is off is turned on. Lights that
        cannot dim are skipped, or refused when named. To turn a light off, use
        turn_off, not a brightness. Returns as soon as the cloud answers: each device's
        outcome says whether the cloud accepted the command and what the cloud now
        records, never whether the device itself changed."""
        return await commands.set_brightness(device, room, kind, brightness)

    @mcp.tool(annotations=_COMMAND)
    @_guarded
    async def set_speed(
        speed: Literal["low", "medium", "high", "max"],
        device: DeviceName = None,
        room: TargetRoom = None,
        kind: Annotated[
            Literal["fan"] | None, Field(description="Every fan, in a room or the home.")
        ] = None,
    ) -> dict:
        """Sets the speed of a fan, or of the fans in a room or the home: low, medium,
        high or max. A fan that is off is turned on at that speed. Returns as soon as
        the cloud answers: each device's outcome says whether the cloud accepted the
        command and what the cloud now records, never whether the device itself
        changed."""
        return await commands.set_speed(device, room, kind, speed)

    @mcp.tool(annotations=_KIND)
    @_guarded
    async def set_device_kind(
        device: Annotated[str, Field(description="A device name from list_devices, case ignored.")],
        kind: Annotated[
            Literal["light", "fan", "appliance", "open_flame_appliance", "no_override"],
            Field(
                description="The kind the device should count as, or `no_override` to remove "
                "its override so that its icon decides again."
            ),
        ],
    ) -> dict:
        """Changes which kind a device counts as, by setting or removing its kind
        override, kept on the host. Use it only when the owner asks. The change applies
        to the very next call. Devices that share the name all take the new kind."""
        return await kinds.set_device_kind(device, kind)

    @mcp.tool(annotations=_CIRCUIT)
    @_guarded
    async def switch_off_circuit(circuit: SwitchedCircuit, panel: SwitchedPanel = None) -> dict:
        """Switches off one metered circuit in the owner's electrical panel, named exactly
        as in list_panels. This cuts power to everything on that circuit, which this server
        cannot know. The result carries a switch-off warning that you must pass on to the
        owner. A circuit switched off this way still shows on at its handle in the panel
        and must not be treated as safe to work on. Switching off the circuit that feeds
        the machine this server runs on, the home's internet connection or the panel's own
        link to the cloud would cut this server off, so it could not switch the circuit
        back on: this is not refused, so mention it to the owner when it may apply.
        The server waits up to about 25 seconds for the panel to report, and the outcome
        says whether the panel reported the circuit off or only the cloud accepted the
        request. This tool has been run against the real service once, on one circuit."""
        return await circuits.switch_off_circuit(circuit, panel)

    @mcp.tool(annotations=_CIRCUIT)
    @_guarded
    async def switch_on_circuit(circuit: SwitchedCircuit, panel: SwitchedPanel = None) -> dict:
        """Switches on one metered circuit that is remotely off, named exactly as in
        list_panels. This restores power to everything on that circuit. A circuit that is
        off at its handle or tripped cannot be switched on remotely: it has to be switched
        on or reset at the panel by a person. The server waits up to about 25 seconds for
        the panel to report, and the outcome says whether the panel reported the circuit on
        or only the cloud accepted the request. This tool has been run against the real
        service once, on one circuit."""
        return await circuits.switch_on_circuit(circuit, panel)

    return mcp


def _use_plain_library_logging() -> None:
    """FastMCP's default log handler colours each line with patterns that take quadratic
    time on a long run of digits or letters, and a caller chooses what some lines hold
    (an unknown client ID is logged whole): one request could keep the server busy for
    minutes. Its plain handler does no such work, and the setting keeps it plain if
    FastMCP configures its logging again."""
    fastmcp.settings.enable_rich_logging = False
    configure_fastmcp_logging(level=fastmcp.settings.log_level)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="leviton-mcp", description=__doc__)
    parser.add_argument(
        "--transport",
        choices=TRANSPORTS,
        default=None,
        help="stdio for a local client (default); http for remote clients through a tunnel "
        "(it also records the history); record to record the history only, serving no "
        "tools and opening no listener. Overrides LEVITON_MCP_TRANSPORT.",
    )
    args = parser.parse_args(argv)
    # argparse does not check a default against `choices`, so the setting is checked here:
    # a typo must not fall through to HTTP mode.
    transport = args.transport or os.environ.get("LEVITON_MCP_TRANSPORT", "stdio")

    install_log_scrubbing()
    _use_plain_library_logging()
    # stdout carries the MCP protocol on stdio, so logs go to stderr.
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    # The HTTP library logs full request URLs, and the energy URLs carry the token. The
    # websocket library logs every frame at DEBUG, and the live connection's sign-in
    # holds the token: it is held too.
    for name in ("httpx2", "httpcore2", "httpx", "httpcore", "websockets"):
        logging.getLogger(name).setLevel(logging.WARNING)

    from leviton_mcp.leviton import connect

    if transport not in TRANSPORTS:
        _LOGGER.error("LEVITON_MCP_TRANSPORT must be stdio, http or record.")
        raise SystemExit(2)
    try:
        settings = Settings.from_env()
    except HomeError as exc:
        _LOGGER.error("%s", exc)
        raise SystemExit(2) from None
    _LOGGER.info("Transport %s.", transport)
    if transport == "stdio":
        build_server(connect(settings), settings).run(transport="stdio", show_banner=False)
        return
    if transport == "record":
        if not asyncio.run(run_recorder(connect(settings), settings)):
            raise SystemExit(1)  # the recorder died: not a configuration error, so not 2
        return

    from leviton_mcp import http  # imported late: stdio never needs the OAuth stack

    try:
        auth = http.load_auth(settings)  # raises rather than serve unprotected
    except HomeError as exc:
        _LOGGER.error("%s", exc)
        raise SystemExit(2) from None
    http.run_http(build_server(connect(settings), settings, auth, recording=True), settings)


async def run_recorder(
    brand: Brand,
    settings: Settings,
    *,
    clock: Clock = utc_now,
    sleep: Sleep = asyncio.sleep,
    timings: RecorderTimings | None = None,
    monotonic: Monotonic = time.monotonic,
) -> bool:
    """Record the history until SIGINT or SIGTERM, serving no tools and opening no
    listener. Then close the live connection, end the window and release the lock.

    False when the recorder died of an unexpected error (logged): the process should
    then exit with a failure status, so that its service manager restarts it.
    """
    timings = timings or RecorderTimings()
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    signals = (signal.SIGINT, signal.SIGTERM)
    for number in signals:
        loop.add_signal_handler(number, stop.set)
    recorder = Recorder(brand, settings, clock, sleep=sleep, timings=timings, monotonic=monotonic)
    task = asyncio.create_task(recorder.run(), name="recorder")
    stopping = asyncio.create_task(stop.wait())
    _LOGGER.info("Recording the history; no tools are served")
    try:
        await asyncio.wait({task, stopping}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopping.cancel()
        for number in signals:
            loop.remove_signal_handler(number)
        try:
            healthy = await stop_recorder(task, timings.stop)
        finally:
            await brand.close()
    if not healthy:
        _LOGGER.error("The recorder stopped after an unexpected error; exiting with status 1")
        return False
    _LOGGER.info("Recorder stopped")
    return True


if __name__ == "__main__":
    main()
