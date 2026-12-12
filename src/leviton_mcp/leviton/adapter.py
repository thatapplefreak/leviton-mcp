"""My Leviton as a brand: finding the home and turning Leviton records into brand records.

Shapes and field names are from ``research/API.md``. Every value from the cloud is
checked for type before use; an answer this code does not understand is
``SERVICE_UNAVAILABLE``, never a guess.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from leviton_mcp import errors
from leviton_mcp.brand import (
    Circuit,
    CommandReport,
    Device,
    DeviceOutcome,
    Home,
    Instruction,
    Panel,
    Panels,
    Speed,
    Usage,
    UsageRow,
    View,
)
from leviton_mcp.errors import HomeError
from leviton_mcp.leviton.client import LevitonHttp, NotSent, Reply
from leviton_mcp.leviton.confirmation import verdict
from leviton_mcp.leviton.icons import kind_for
from leviton_mcp.leviton.live import LiveConnection, SocketOpener, open_websocket
from leviton_mcp.leviton.session import MyLevitonSession
from leviton_mcp.times import Clock

_LOGGER = logging.getLogger(__name__)

NO_ROOM = "No room"
FAN_SPEED_MODELS = frozenset({"D24SF"})  # the only fan-speed controller seen
PLACEHOLDER_MODEL_PREFIX = "NONE-"  # ordinary breakers, listed without readings
WHOLE_HOME_USAGE_TYPE = "GRID_POWER"

# Speed levels confirmed live: 25, 50, 75 and 100. In-between levels go to the nearest.
_SPEED_LEVELS: tuple[tuple[int, Speed], ...] = ((25, "low"), (50, "medium"), (75, "high"))
SPEED_LEVEL: dict[Speed, int] = {"low": 25, "medium": 50, "high": 75, "max": 100}
_POWER_ON = {"power": "ON"}


@dataclass(frozen=True)
class Timings:
    """How long a command waits, in seconds. Fixed in code; tests shorten them."""

    ready: float = 5.0  # from connecting to "ready", else carry on without it
    settle: float = 1.0  # after subscribing, before the first request
    request: float = 10.0  # one command request
    confirm: float = 5.0  # for the device's own message, after its last request


@dataclass
class _Sending:
    """One device's progress through a command."""

    switch_id: str
    bodies: list[dict[str, Any]]
    sent: dict[str, Any] = field(default_factory=dict)  # every field handed over, merged
    mark: int = 0
    deadline: float = 0.0
    outcome: DeviceOutcome | None = None  # decided without the device's message
    waiting: bool = False
    handed: bool = False  # a request was handed to the network
    turn_on_sent: bool = False  # a turn-on request was handed to the network
    no_answer: bool = False


# view -> (request path suffix, date parameter name)
_ENERGY_CALLS: dict[str, tuple[str, str]] = {
    "day": ("Day", "startDay"),
    "7_days": ("Week", "startDay"),
    "30_days": ("Month", "billingDayInMonth"),
    "12_months": ("Year", "billingDayInEndMonth"),
}


def _not_understood() -> HomeError:
    return HomeError(
        errors.SERVICE_UNAVAILABLE, "My Leviton gave an answer this server does not understand."
    )


def _require_ok(reply: Reply) -> None:
    if reply.status == 200:
        return
    if reply.status == 429:
        raise HomeError(errors.RATE_LIMITED, "My Leviton is limiting requests. Try later.")
    _LOGGER.warning("My Leviton answered HTTP %d", reply.status)
    raise HomeError(errors.SERVICE_UNAVAILABLE, "My Leviton could not answer right now.")


def _records(reply: Reply) -> list[dict[str, Any]]:
    _require_ok(reply)
    if not isinstance(reply.body, list) or not all(isinstance(r, dict) for r in reply.body):
        raise _not_understood()
    return reply.body


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _int(value: Any) -> int | None:
    number = _number(value)
    return None if number is None else int(number)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _speed(level: int) -> tuple[Speed, bool]:
    for top, speed in _SPEED_LEVELS:
        if level <= top + 12:  # 25..37 low, 38..62 medium, 63..87 high
            return speed, level == top
    return "max", level == 100


def _device(record: dict[str, Any], rooms: Mapping[Any, str]) -> Device:
    fan_controller = record.get("model") in FAN_SPEED_MODELS
    if fan_controller:
        control = "fan_speeds"
    elif record.get("canSetLevel") is True:
        control = "dimmer"
    else:
        control = "on_off"
    kind, from_icon = kind_for(record.get("customType"), fan_controller)
    level = _int(record.get("brightness"))
    brightness = brightness_range = speed = None
    speed_exact = True
    if control == "dimmer":
        brightness = level
        low, high = _int(record.get("minLevel")), _int(record.get("maxLevel"))
        brightness_range = (low, high) if low is not None and high is not None else None
    elif control == "fan_speeds" and level is not None:
        speed, speed_exact = _speed(level)
    return Device(
        key=str(record.get("id")),
        name=_text(record.get("name")) or "Unnamed device",
        room=rooms.get(record.get("residentialRoomId"), NO_ROOM),
        kind=kind,
        kind_from_icon=from_icon,
        control=control,
        online=record.get("connected") is True,
        on=record.get("power") == "ON",
        brightness=brightness,
        brightness_range=brightness_range,
        speed=speed,
        speed_exact=speed_exact,
    )


def _circuit(record: dict[str, Any], hub_key: str) -> Circuit:
    position = _int(record.get("position"))
    if position is None:
        raise _not_understood()
    model = record.get("model")
    metered = (
        isinstance(model, str) and bool(model) and not model.startswith(PLACEHOLDER_MODEL_PREFIX)
    )
    poles = _int(record.get("poles"))
    watts = leg_watts = None
    if metered:
        legs = (_number(record.get("power")), _number(record.get("power2")))
        if legs != (None, None):  # no reading at all is not a reading of 0
            watts = round(sum(leg or 0.0 for leg in legs))
        if poles == 2:
            leg_watts = tuple(None if leg is None else round(leg) for leg in legs)
    return Circuit(
        key=circuit_key(hub_key, position),
        name=_text(record.get("name")) or f"Position {position}",
        position=position,
        poles=poles,
        rated_amps=_int(record.get("currentRating")),
        metered=metered,
        watts=watts,
        leg_watts=leg_watts,
    )


def circuit_key(hub_key: str, position: int | str) -> str:
    return f"{hub_key}#{position}"


def _usage_rows(raw: Any, view: View, latest: datetime) -> tuple[UsageRow, ...]:
    """Rows as brand rows. *latest* is the start of the current hour, local and naive;
    rows that start after it (day view) or after its month (12-month view) are dropped."""
    if not isinstance(raw, list):
        raise _not_understood()
    rows = []
    for item in raw:
        if not isinstance(item, dict):
            raise _not_understood()
        stamp = item.get("timestamp")
        kwh, cost = _number(item.get("total")), _number(item.get("totalCost"))
        if not isinstance(stamp, str) or kwh is None or cost is None:
            raise _not_understood()
        try:
            moment = datetime.fromisoformat(stamp[:19] if len(stamp) > 10 else stamp)
        except ValueError:
            raise _not_understood() from None
        if view == "day":
            if moment > latest:
                continue  # an hour that has not started yet
            start = moment.strftime("%Y-%m-%dT%H:%M")
        else:
            if view == "12_months" and (moment.year, moment.month) > (latest.year, latest.month):
                continue  # a month that has not started yet
            start = moment.date().isoformat()
        rows.append(UsageRow(start, kwh, cost))
    return tuple(rows)


@dataclass(frozen=True)
class _Residence:
    key: str
    time_zone: str
    rate: float | None


def _bodies(order: Instruction) -> list[dict[str, Any]]:
    """The confirmed single-field requests for *order*, in the order to send them.

    Brightness (or speed) goes before power, so that a light that was off does not
    come on at its old brightness first.
    """
    if order.what == "power_on":
        return [dict(_POWER_ON)]
    if order.what == "power_off":
        return [{"power": "OFF"}]
    if order.what == "brightness" and order.brightness is not None:
        first = {"brightness": order.brightness}
    elif order.what == "speed" and order.speed is not None:
        first = {"brightness": SPEED_LEVEL[order.speed]}
    else:
        raise HomeError(errors.INTERNAL, "Unexpected internal error. See the server log.")
    return [first, dict(_POWER_ON)] if order.then_turn_on else [first]


# A refusal that stops the rest of a command, and why.
_STOPPING = {429: "rate_limited", 401: "sign_in_rejected"}
# Errors from sending a request that leave unknown whether the cloud got it.
_NO_ANSWER = (errors.TIMEOUT, errors.SERVICE_UNAVAILABLE)


class MyLeviton:
    """The brand implementation for My Leviton. Implements ``brand.Brand``."""

    def __init__(
        self,
        session: MyLevitonSession,
        http: LevitonHttp,
        clock: Clock,
        *,
        socket_opener: SocketOpener = open_websocket,
        timings: Timings | None = None,
    ) -> None:
        self._session = session
        self._http = http
        self._clock = clock
        self._socket_opener = socket_opener
        self._timings = timings or Timings()
        self._residence: _Residence | None = None

    async def close(self) -> None:
        await self._http.close()

    async def _get(self, path: str) -> list[dict[str, Any]]:
        return _records(await self._session.get(path))

    async def _home(self) -> _Residence:
        """The one home, cached for the life of the process."""
        if self._residence is not None:
            return self._residence
        user_id = await self._session.user_id()
        permissions = await self._get(f"/Person/{user_id}/residentialPermissions")
        accounts = _unique(p.get("residentialAccountId") for p in permissions)
        residences: dict[str, dict[str, Any]] = {}
        for account in accounts:
            for residence in await self._get(f"/ResidentialAccounts/{account}/residences"):
                if residence.get("id") is not None:
                    residences.setdefault(str(residence["id"]), residence)
        if not residences:
            raise HomeError(errors.NO_DATA, "The My Leviton account has no home.")
        if len(residences) > 1:
            raise HomeError(
                errors.UNSUPPORTED,
                "The My Leviton account has more than one home. This server supports exactly one.",
            )
        key, record = next(iter(residences.items()))
        zone = record.get("timezone")
        time_zone = zone.get("id") if isinstance(zone, dict) else None
        if not isinstance(time_zone, str) or not time_zone:
            raise HomeError(
                errors.SERVICE_UNAVAILABLE, "My Leviton did not give the home's time zone."
            )
        rate = _number(record.get("energyCost"))
        self._residence = _Residence(key, time_zone, rate if rate else None)
        return self._residence

    async def read_home(self) -> Home:
        home = await self._home()
        switches = await self._get(f"/Residences/{home.key}/iotSwitches")
        room_records = await self._get(f"/Residences/{home.key}/residentialRooms")
        rooms = {
            r.get("id"): _text(r.get("name")) or NO_ROOM
            for r in room_records
            if r.get("id") is not None
        }
        devices = tuple(_device(s, rooms) for s in switches if s.get("deleted") is not True)
        names = list(dict.fromkeys(rooms.values()))
        if any(d.room == NO_ROOM for d in devices) and NO_ROOM not in names:
            names.append(NO_ROOM)
        return Home(rooms=tuple(names), devices=devices)

    async def read_panels(self) -> Panels:
        home = await self._home()
        hubs = await self._get(f"/Residences/{home.key}/iotWhems")
        panels = []
        grid_legs: list[tuple[float | None, float | None]] = []
        for index, hub in enumerate(hubs, start=1):
            if hub.get("id") is None:
                raise _not_understood()
            hub_key = str(hub["id"])
            breakers = await self._get(f"/IotWhems/{hub_key}/residentialBreakers")
            transformers = await self._get(f"/IotWhems/{hub_key}/iotCts")
            grid = [t for t in transformers if t.get("usageType") == WHOLE_HOME_USAGE_TYPE]
            grid_legs += [
                (_number(t.get("activePower")), _number(t.get("activePower2"))) for t in grid
            ]
            panels.append(
                Panel(
                    key=hub_key,
                    name=_text(hub.get("name")) or f"Panel {index}",
                    online=hub.get("connected") is True,
                    measures_whole_home=bool(grid),
                    circuits=tuple(_circuit(b, hub_key) for b in breakers),
                )
            )
        watts, reason = None, None
        if not grid_legs:
            reason = "No panel has a whole-home measurement."
        elif len(grid_legs) > 1:
            reason = "More than one whole-home measurement was found, so neither is used."
        elif grid_legs[0] == (None, None):
            reason = "No whole-home draw has been reported."
        else:
            watts = round(sum(leg or 0.0 for leg in grid_legs[0]))
        return Panels(panels=tuple(panels), whole_home_watts=watts, whole_home_reason=reason)

    async def read_usage(self, view: View) -> Usage:
        home = await self._home()
        try:
            zone = ZoneInfo(home.time_zone)
        except ZoneInfoNotFoundError, ValueError:
            raise HomeError(
                errors.SERVICE_UNAVAILABLE, "My Leviton gave a time zone this server does not know."
            ) from None
        now = self._clock().astimezone(zone)
        suffix, date_parameter = _ENERGY_CALLS[view]
        reply = await self._session.get(
            f"/Residences/getAllEnergyConsumptionFor{suffix}",
            {"id": home.key, date_parameter: now.date().isoformat(), "timezone": home.time_zone},
            token_in_query=True,
        )
        no_data = HomeError(errors.NO_DATA, "My Leviton has no usage figures for this view.")
        if reply.status == 501:
            raise no_data
        _require_ok(reply)
        body = reply.body
        if not isinstance(body, dict) or not body.get("totals"):
            raise no_data
        latest = now.replace(minute=0, second=0, microsecond=0, tzinfo=None)
        panels: dict[str, tuple[UsageRow, ...]] = {}
        circuits: dict[str, tuple[UsageRow, ...]] = {}
        for key, part in body.items():
            if not isinstance(part, dict) or "residentialBreakers" not in part:
                continue  # switches are listed too, with nothing useful
            panels[key] = _usage_rows(part.get("totals", []), view, latest)
            by_position = part["residentialBreakers"]
            if not isinstance(by_position, dict):
                raise _not_understood()
            for position, rows in by_position.items():
                circuits[circuit_key(key, position)] = _usage_rows(rows, view, latest)
        return Usage(
            rate=home.rate,
            time_zone=home.time_zone,
            whole_home=_usage_rows(body["totals"], view, latest),
            panels=panels,
            circuits=circuits,
        )

    async def run_command(
        self,
        instructions: Sequence[tuple[Device, Instruction]],
        before_first_request: Callable[[], None],
    ) -> CommandReport:
        plans = [_Sending(device.key, _bodies(order)) for device, order in instructions]
        if not all(p.switch_id.isascii() and p.switch_id.isdigit() for p in plans):
            raise _not_understood()  # switch IDs are numbers; checked before anything is sent
        timings = self._timings
        async with asyncio.timeout(timings.request):
            login = await self._session.login_response()
        live = LiveConnection(self._socket_opener, login)
        counted = False

        def first_request() -> None:
            nonlocal counted
            if not counted:
                counted = True
                before_first_request()

        stop: str | None = None
        try:  # the connection is closed on every way out, cancellation included
            opened = await live.open_and_watch(
                [int(p.switch_id) for p in plans],
                ready_timeout=timings.ready,
                settle=timings.settle,
            )
            for plan in plans:
                if stop is not None:
                    plan.outcome = DeviceOutcome("not_sent")
                    continue
                stop = await self._send_all(plan, live, first_request)
            await self._wait(plans, live)
        finally:
            await live.close()
        outcomes = tuple(self._outcome(p, live, opened) for p in plans)
        return CommandReport(outcomes, opened, stop)

    async def _send_all(
        self, plan: _Sending, live: LiveConnection, first_request: Callable[[], None]
    ) -> str | None:
        """Send one device its requests, one after the other, never twice. Returns why
        the rest of the command must stop, if it must.

        The token is obtained as its own step before each request, because it may need
        a sign-in: a failure there means the request was never sent. Only a request
        handed to the network counts as sent.
        """
        plan.mark = live.mark()
        limit = self._timings.request
        for index, body in enumerate(plan.bodies):
            try:
                async with asyncio.timeout(limit):
                    token = await self._session.command_token()
            except (HomeError, TimeoutError) as exc:
                code = exc.code if isinstance(exc, HomeError) else errors.TIMEOUT
                _LOGGER.warning("A command request was not sent: no token (%s)", code)
                return self._not_sent(plan, index, "sign_in_failed")
            try:
                self._session.check_command(plan.switch_id, body)  # the client's own guard
            except HomeError as exc:
                _LOGGER.error("A command request was not sent: %s", exc.code)
                return self._not_sent(plan, index, "not_sendable")
            first_request()
            try:
                async with asyncio.timeout(limit):
                    reply = await self._session.send_command(plan.switch_id, body, token, limit)
            except NotSent:
                # Nothing was written to the network, so nothing can have changed. The
                # cloud cannot be reached: leave the rest alone too.
                return self._not_sent(plan, index, "could_not_connect")
            except (HomeError, TimeoutError) as exc:
                if isinstance(exc, HomeError) and exc.code not in _NO_ANSWER:
                    # Refused by this server before it reached the network.
                    _LOGGER.error("A command request was not sent: %s", exc.code)
                    return self._not_sent(plan, index, "not_sendable")
                # Handed over, but whether the cloud applied it is unknown, so the device
                # may still report.
                self._handed(plan, body)
                plan.no_answer = plan.waiting = True
                plan.deadline = live.now() + self._timings.confirm
                return "no_answer_from_cloud"
            self._handed(plan, body)
            if reply.status != 200:
                _LOGGER.warning("My Leviton refused a command request: HTTP %d", reply.status)
                if index > 0:
                    reason = "turned_on_refused"
                else:
                    reason = _STOPPING.get(reply.status, "cloud_refused")
                plan.outcome = DeviceOutcome(
                    "failed", reason, reply.status, plan.turn_on_sent, reached_cloud=True
                )
                return _STOPPING.get(reply.status)
        plan.waiting = True
        plan.deadline = live.now() + self._timings.confirm
        return None

    @staticmethod
    def _handed(plan: _Sending, body: dict[str, Any]) -> None:
        plan.handed = True
        plan.sent.update(body)
        plan.turn_on_sent = plan.turn_on_sent or body == _POWER_ON

    @staticmethod
    def _not_sent(plan: _Sending, index: int, reason: str) -> str:
        """The device whose request at *index* could not be sent. Returns the stop."""
        if index == 0:
            plan.outcome = DeviceOutcome("not_sent", reason)
        else:  # the brightness or speed went; the turn-on did not
            plan.outcome = DeviceOutcome(
                "failed", "turn_on_not_sent", None, plan.turn_on_sent, reached_cloud=True
            )
        return reason

    async def _wait(self, plans: list[_Sending], live: LiveConnection) -> None:
        """Until every device sent to has confirmed or its wait has ended."""
        while live.open:
            pending = [
                p
                for p in plans
                if p.waiting
                and live.now() < p.deadline
                and verdict(p.sent, live.messages_since(p.mark, p.deadline), p.switch_id) is None
            ]
            if not pending:
                return
            seen = live.mark()
            await live.wait_for_message(seen, min(p.deadline for p in pending) - live.now())

    def _outcome(self, plan: _Sending, live: LiveConnection, opened: bool) -> DeviceOutcome:
        if plan.outcome is not None:
            return plan.outcome
        found = verdict(plan.sent, live.messages_since(plan.mark, plan.deadline), plan.switch_id)
        if found == "confirmed":
            return DeviceOutcome("confirmed", None, None, plan.turn_on_sent, reached_cloud=True)
        if found == "different":
            reason = "device_reported_different_state"
        elif plan.no_answer:
            reason = "no_answer_from_cloud"
        elif not opened:
            reason = "no_live_connection"
        elif live.ended_at is not None and live.ended_at < plan.deadline:
            reason = "live_connection_lost"  # it dropped before this device's wait ended
        else:
            reason = "no_device_message"
        return DeviceOutcome("unconfirmed", reason, None, plan.turn_on_sent, reached_cloud=True)


def _unique(values: Iterable[Any]) -> list[Any]:
    return list(dict.fromkeys(v for v in values if v is not None))
