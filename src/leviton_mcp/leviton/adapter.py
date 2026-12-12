"""My Leviton as a brand: finding the home and turning Leviton records into brand records.

Shapes and field names are from ``research/API.md``. Every value from the cloud is
checked for type before use. A read answer this code does not understand is
``SERVICE_UNAVAILABLE``, never a guess; a command answer it cannot read is reported as
not readable.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from leviton_mcp import errors
from leviton_mcp.brand import (
    NOT_READABLE,
    Circuit,
    CommandReport,
    Device,
    DeviceOutcome,
    Home,
    Instruction,
    LiveFeed,
    Outcome,
    Panel,
    Panels,
    Record,
    Usage,
    UsageRow,
    View,
)
from leviton_mcp.errors import HomeError
from leviton_mcp.journal import CommandJournal, JournalEntry
from leviton_mcp.leviton.client import LevitonHttp, NotSent, Reply
from leviton_mcp.leviton.icons import kind_for
from leviton_mcp.leviton.levels import SPEED_LEVEL, speed_of
from leviton_mcp.leviton.live import SocketOpener, open_feed, open_websocket
from leviton_mcp.leviton.session import RETRY_PAUSE, MyLevitonSession
from leviton_mcp.times import Clock

_LOGGER = logging.getLogger(__name__)

NO_ROOM = "No room"
FAN_SPEED_MODELS = frozenset({"D24SF"})  # the only fan-speed controller seen
PLACEHOLDER_MODEL_PREFIX = "NONE-"  # ordinary breakers, listed without readings
WHOLE_HOME_USAGE_TYPE = "GRID_POWER"

_POWER_ON = {"power": "ON"}


@dataclass(frozen=True)
class Timings:
    """Limits and pauses, in seconds. Fixed in code; tests shorten them."""

    request: float = 10.0  # one command request, and getting its token
    retry_pause: float = RETRY_PAUSE  # before a read with a passing server error is resent
    # The live connection (only the recorder opens it).
    open: float = 15.0  # TCP, TLS and the upgrade
    ready: float = 15.0  # from opening to the "ready" status
    silence: float = 90.0  # nothing received for this long: the connection is dead
    close: float = 2.0  # the close handshake, then the socket is dropped
    token_check: float = 60.0  # how often the session's token is compared
    token_check_limit: float = 60.0  # one token check (it may sign in)


@dataclass
class _Sending:
    """One device's progress through a command."""

    device: Device
    order: Instruction
    handed: bool = False  # a request was handed to the network
    turn_on_sent: bool = False  # a turn-on request was handed to the network
    level_accepted: bool = False  # the brightness or speed request was answered 200
    recorded: Record | Literal["not_readable"] | None = None  # from the last 200 answer
    outcome: DeviceOutcome | None = None

    def done(self, outcome: Outcome, reason: str | None = None, status: int | None = None) -> None:
        self.outcome = DeviceOutcome(
            outcome,
            reason,
            status,
            reached_cloud=self.handed,
            turn_on_sent=self.turn_on_sent,
            level_accepted=self.level_accepted,
            recorded=self.recorded,
        )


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
        speed, speed_exact = speed_of(level)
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
        occupied=occupied if isinstance(occupied := record.get("motionOccupied"), bool) else None,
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


def _first_body(order: Instruction) -> dict[str, Any]:
    """The first confirmed single-field request for *order*.

    A brightness or speed goes first and alone: a light that was off must never be asked
    to come on at its old brightness first. Whether "power on" follows depends on the
    cloud's answer to it.
    """
    if order.what == "power_on":
        return dict(_POWER_ON)
    if order.what == "power_off":
        return {"power": "OFF"}
    if order.what == "brightness" and order.brightness is not None:
        return {"brightness": order.brightness}
    if order.what == "speed" and order.speed is not None:
        return {"brightness": SPEED_LEVEL[order.speed]}
    raise HomeError(errors.INTERNAL, "Unexpected internal error. See the server log.")


def _answer(body: Any, device: Device) -> tuple[bool | None, Record | None]:
    """What the cloud's answer to a switch PATCH (the whole updated switch) shows: whether
    the device is on (None when that cannot be read), and the record (None when it
    cannot be read). A dimmer's or fan's answer without a whole-number ``brightness``
    shows the power but no readable record: a missing value is not a different one."""
    if not isinstance(body, dict) or body.get("power") not in ("ON", "OFF"):
        return None, None
    if "id" in body and str(body["id"]) != device.key:
        return None, None
    on = body["power"] == "ON"
    if device.control == "on_off":
        return on, Record(on)
    level = body.get("brightness")
    if (
        isinstance(level, bool)
        or not isinstance(level, (int, float))
        or not math.isfinite(level)
        or not float(level).is_integer()
    ):
        return on, None
    if device.control == "dimmer":
        return on, Record(on, brightness=int(level))
    speed, exact = speed_of(int(level))
    return on, Record(on, speed=speed, speed_exact=exact)


# A refusal that stops the rest of a command, and why.
_STOPPING = {429: "rate_limited", 401: "sign_in_rejected"}
# Errors from sending a request that leave unknown whether the cloud got it.
_NO_ANSWER = (errors.TIMEOUT, errors.SERVICE_UNAVAILABLE)


@dataclass(frozen=True)
class _Unsent:
    """A request that was never handed to the network, and why."""

    reason: str


@dataclass(frozen=True)
class _Unanswered:
    """A request handed to the network that got no answer."""


class MyLeviton:
    """The brand implementation for My Leviton. Implements ``brand.Brand``."""

    def __init__(
        self,
        session: MyLevitonSession,
        http: LevitonHttp,
        clock: Clock,
        *,
        timings: Timings | None = None,
        journal: CommandJournal | None = None,
        opener: SocketOpener = open_websocket,
    ) -> None:
        self._session = session
        self._http = http
        self._clock = clock
        self._timings = timings or Timings()
        self._residence: _Residence | None = None
        self._journal = journal
        self._opener = opener
        self._matched: set[JournalEntry] = set()  # journal entries a change already used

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
        return Home(rooms=tuple(names), devices=devices, time_zone=home.time_zone)

    def sign_in_retry_at(self) -> datetime | None:
        return self._session.sign_in_retry_at()

    async def open_live_feed(self, devices: Sequence[Device]) -> LiveFeed:
        return await open_feed(
            self._opener,
            self._session,
            self._journal,
            self._matched,
            self._clock,
            self._timings,
            devices,
        )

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
        plans = [_Sending(device, order) for device, order in instructions]
        for plan in plans:
            _first_body(plan.order)  # every instruction is complete before anything is sent
            if not (plan.device.key.isascii() and plan.device.key.isdigit()):
                raise _not_understood()  # switch IDs are numbers
        counted = False

        def first_request() -> None:
            nonlocal counted
            if not counted:
                counted = True
                before_first_request()

        stop: str | None = None
        for plan in plans:
            if stop is not None:
                plan.done("not_sent")
                continue
            stop = await self._send_device(plan, first_request)
        outcomes = tuple(p.outcome or DeviceOutcome("not_sent") for p in plans)
        return CommandReport(outcomes, stop)

    async def _send_device(self, plan: _Sending, first_request: Callable[[], None]) -> str | None:
        """Send one device its requests, one after the other, never twice, and decide its
        outcome. Returns why the rest of the command must stop, if it must.

        A brightness or speed is followed by "power on" only when the cloud's 200 answer
        does not readably show the device's power on, whatever it shows of the brightness
        (confirmed live on the models tested: it does). Nothing follows a request that was
        not answered 200.
        """
        level = plan.order.what in ("brightness", "speed")
        body = _first_body(plan.order)
        sent = await self._send_one(plan, body, first_request)
        if isinstance(sent, _Unsent):
            plan.done("not_sent", sent.reason)
            return sent.reason
        if isinstance(sent, _Unanswered):
            plan.done("unknown", "no_answer_from_cloud")
            return "no_answer_from_cloud"
        if sent.status != 200:
            return self._not_accepted(plan, sent.status, "cloud_refused")
        on, record = _answer(sent.body, plan.device)
        plan.recorded = record or NOT_READABLE
        if level:
            plan.level_accepted = True
            if on is not True:  # decided by the answer's power alone
                sent = await self._send_one(plan, dict(_POWER_ON), first_request)
                if isinstance(sent, _Unsent):
                    plan.done("failed", "turn_on_not_sent")
                    return sent.reason
                if isinstance(sent, _Unanswered):
                    plan.done("unknown", "no_answer_from_cloud")
                    return "no_answer_from_cloud"
                if sent.status != 200:
                    return self._not_accepted(plan, sent.status, "power_on_refused")
                _, record = _answer(sent.body, plan.device)
                plan.recorded = record or NOT_READABLE
        if record is None:
            plan.done("accepted", "record_not_readable")
        elif not record.shows(plan.order):
            plan.done("accepted", "record_differs")
        else:
            plan.done("accepted")
        return None

    @staticmethod
    def _not_accepted(plan: _Sending, status: int, refusal: str) -> str | None:
        """A request the cloud answered with a status other than 200. Only a 4xx is a
        refusal; after anything else the request may have been applied."""
        _LOGGER.warning("My Leviton answered a command request with HTTP %d", status)
        if 400 <= status <= 499:
            stop = _STOPPING.get(status)
            reason = refusal if refusal == "power_on_refused" else stop or refusal
            plan.done("failed", reason, status)
            return stop
        # A gateway error does not show that nothing was applied, and a 202, 204 or
        # redirect may mean it was.
        reason = "cloud_error" if status >= 500 else "answer_not_understood"
        plan.done("unknown", reason, status)
        return reason

    async def _send_one(
        self, plan: _Sending, body: dict[str, Any], first_request: Callable[[], None]
    ) -> Reply | _Unsent | _Unanswered:
        """Hand one request to the network, once.

        The token is obtained as its own step before the request, because it may need a
        sign-in: a failure there means the request was never sent. The client's own guard
        runs next, and only then does the cap count the command. Only a request handed
        to the network counts as sent.
        """
        limit = self._timings.request
        switch_id = plan.device.key
        try:
            async with asyncio.timeout(limit):
                token = await self._session.command_token()
        except (HomeError, TimeoutError) as exc:
            code = exc.code if isinstance(exc, HomeError) else errors.TIMEOUT
            _LOGGER.warning("A command request was not sent: no token (%s)", code)
            return _Unsent("sign_in_failed")
        try:
            self._session.check_command(switch_id, body)  # the client's own guard
        except HomeError as exc:
            _LOGGER.error("A command request was not sent: %s", exc.code)
            return _Unsent("not_sendable")
        first_request()
        if self._journal is not None:  # never raises: a command goes on regardless
            # Off the event loop: the journal's lock may be held for a moment by another
            # process.
            if "power" in body:
                await asyncio.to_thread(
                    self._journal.append, switch_id, power=body["power"] == "ON"
                )
            else:
                await asyncio.to_thread(
                    self._journal.append, switch_id, brightness=body["brightness"]
                )
        try:
            async with asyncio.timeout(limit):
                reply = await self._session.send_command(switch_id, body, token, limit)
        except NotSent:
            # Nothing was written to the network, so nothing can have changed. The
            # cloud cannot be reached: the rest are left alone too.
            return _Unsent("could_not_connect")
        except (HomeError, TimeoutError) as exc:
            if isinstance(exc, HomeError) and exc.code not in _NO_ANSWER:
                # Refused by this server before it reached the network.
                _LOGGER.error("A command request was not sent: %s", exc.code)
                return _Unsent("not_sendable")
            self._handed(plan, body)
            return _Unanswered()
        self._handed(plan, body)
        return reply

    @staticmethod
    def _handed(plan: _Sending, body: dict[str, Any]) -> None:
        plan.handed = True
        plan.turn_on_sent = plan.turn_on_sent or body == _POWER_ON


def _unique(values: Iterable[Any]) -> list[Any]:
    return list(dict.fromkeys(v for v in values if v is not None))
