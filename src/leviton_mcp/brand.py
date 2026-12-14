"""The one internal interface between the tools and a brand's cloud, and the records it returns.

Everything here is brand-neutral. A brand implementation turns its own records into
these, and raises only ``HomeError`` with a fixed message. Keys are opaque and are
never shown to clients. Kind overrides, name matching, filtering and the wording of
results sit above this interface, in the tool surface.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal, Protocol

# Set in the recorder's own tasks: a call made for the recorder must not sign in again
# within 15 minutes of a failed sign-in. Tool calls never set it.
FOR_RECORDER: ContextVar[bool] = ContextVar("for_recorder", default=False)

Kind = Literal["light", "fan", "appliance", "open_flame_appliance"]
KINDS: tuple[Kind, ...] = ("light", "fan", "appliance", "open_flame_appliance")
Control = Literal["on_off", "dimmer", "fan_speeds"]
Speed = Literal["low", "medium", "high", "max"]
View = Literal["day", "7_days", "30_days", "12_months"]
Outcome = Literal["accepted", "unknown", "refused_offline", "skipped", "failed", "not_sent"]
# A circuit's handle at the panel, as the panel reports it.
Handle = Literal["on", "off", "tripped", "not_reporting", "unknown"]
TripCause = Literal["overload", "short_circuit", "ground_fault", "other"]
# A remote-capable circuit's remote switch, as the panel reports it.
RemoteSwitch = Literal[
    "on", "off", "pending_on", "pending_off", "failed_on", "failed_off", "error",
    "overvoltage", "unknown",
]  # fmt: skip
# A metered circuit's state, derived from its handle and its remote switch.
CircuitState = Literal["on", "remotely_off", "off_at_panel", "tripped", "not_reporting", "unknown"]
Direction = Literal["off", "on"]
CircuitOutcome = Literal["reported", "accepted", "unknown", "failed", "not_sent"]


@dataclass(frozen=True)
class Device:
    key: str
    name: str
    room: str
    kind: Kind  # what the icon and hardware suggest, before any kind override
    kind_from_icon: bool  # False when the default rule decided the kind
    control: Control
    online: bool
    on: bool
    brightness: int | None = None  # dimmers only, 1 to 100 as the brand's app shows it
    brightness_range: tuple[int, int] | None = None  # dimmers only
    speed: Speed | None = None  # fan-speed controllers only
    speed_exact: bool = True  # False when the stored level lay between two speeds
    # True or False for a device that reports occupancy; None for one that does not.
    occupied: bool | None = None

    def record(self) -> Record:
        """The device's state as the cloud recorded it."""
        return Record(self.on, self.brightness, self.speed, self.speed_exact)


@dataclass(frozen=True)
class Home:
    rooms: tuple[str, ...]
    devices: tuple[Device, ...]
    time_zone: str = "UTC"  # the home's IANA zone


@dataclass(frozen=True)
class Circuit:
    key: str
    name: str
    position: int
    poles: int | None
    rated_amps: int | None
    metered: bool
    # Metered circuits only: the sum of the legs, one missing leg as 0; None with no reading.
    watts: int | None
    leg_watts: tuple[int | None, ...] | None = None  # metered circuits with two poles
    # Metered circuits only (None otherwise): the handle, and why it tripped.
    handle: Handle | None = None
    trip_cause: TripCause | None = None
    # True only for a metered circuit the cloud offers for remote switching.
    remote_capable: bool = False
    remote: RemoteSwitch | None = None  # remote-capable circuits only
    locked: bool = False  # the cloud marks the circuit locked (meaning not established)
    # Opaque: what the brand switches the circuit by. Remote-capable circuits only, and
    # only when the brand's id is usable; never shown to clients.
    switching_key: str | None = None

    @property
    def state(self) -> CircuitState | None:
        """The circuit's state from its handle and remote switch; None when not metered."""
        if not self.metered or self.handle is None:
            return None
        if self.handle == "tripped":
            return "tripped"
        if self.handle == "off":
            return "off_at_panel"
        if self.handle in ("not_reporting", "unknown"):
            return self.handle
        if not self.remote_capable or self.remote == "on":
            return "on"
        if self.remote == "off":
            return "remotely_off"
        return "unknown"


@dataclass(frozen=True)
class Panel:
    key: str
    name: str
    online: bool
    measures_whole_home: bool
    circuits: tuple[Circuit, ...]


@dataclass(frozen=True)
class Panels:
    panels: tuple[Panel, ...]
    whole_home_watts: int | None
    whole_home_reason: str | None = None  # why there is no whole-home figure


@dataclass(frozen=True)
class UsageRow:
    start: str  # local date, or local date and time to the minute for hourly rows
    kwh: float
    cost: float


@dataclass(frozen=True)
class Usage:
    rate: float | None  # per kWh; None when no rate is saved
    time_zone: str  # IANA name
    whole_home: tuple[UsageRow, ...]
    panels: Mapping[str, tuple[UsageRow, ...]]  # by panel key
    circuits: Mapping[str, tuple[UsageRow, ...]]  # by circuit key


@dataclass(frozen=True)
class Instruction:
    """What one device is told to do by a command.

    ``power_on`` and ``power_off`` take no value. ``brightness`` takes a value already
    kept within the light's range, and ``speed`` a speed. A brightness or speed means
    "at this level, and on": the brand sends the fewest confirmed requests that ask for
    that, deciding from the cloud's answers.
    """

    what: Literal["power_on", "power_off", "brightness", "speed"]
    brightness: int | None = None
    speed: Speed | None = None


@dataclass(frozen=True)
class Record:
    """A device's state as the cloud records it: from a read, or from its answer to a
    command request."""

    on: bool
    brightness: int | None = None  # dimmers only
    speed: Speed | None = None  # fan-speed controllers only
    speed_exact: bool = True  # False when the stored level lay between two speeds

    def shows(self, order: Instruction) -> bool:
        """Whether this record shows what *order* asks for: on or off, and for a
        brightness or speed, that level exactly."""
        if order.what == "power_off":
            return not self.on
        if not self.on:
            return False
        if order.what == "brightness":
            return self.brightness == order.brightness
        if order.what == "speed":
            return self.speed == order.speed and self.speed_exact
        return True


NOT_READABLE: Literal["not_readable"] = "not_readable"


@dataclass(frozen=True)
class DeviceOutcome:
    """What became of one device in a command."""

    outcome: Outcome
    reason: str | None = None
    http_status: int | None = None  # the cloud's answer, when a status caused the reason
    reached_cloud: bool = False  # at least one request was handed to the network
    turn_on_sent: bool = False  # a request to turn the device on was handed to the network
    level_accepted: bool = False  # the brightness or speed request was answered 200
    # From the cloud's last 200 answer for the device: None when there was none, or
    # NOT_READABLE when that answer could not be read.
    recorded: Record | Literal["not_readable"] | None = None


@dataclass(frozen=True)
class CommandReport:
    outcomes: tuple[DeviceOutcome, ...]  # one per device, in the order given
    # Why the devices marked not_sent were left alone, when any were.
    stopped_by: str | None = None


class CircuitReason(StrEnum):
    """Why a circuit command had its outcome, and why a circuit cannot be switched now.
    Defined once, so that a misspelt reason fails where it is used, not in a client's
    result. Each value is the word clients see."""

    # Nothing was sent: the circuit's state (checked in this order).
    PANEL_OFFLINE = "panel_offline"
    LOCKED = "locked"
    TRIPPED = "tripped"
    OFF_AT_PANEL = "off_at_panel"
    NOT_REPORTING = "not_reporting"
    STATE_UNKNOWN = "state_unknown"
    REMOTE_SWITCH_BUSY = "remote_switch_busy"
    REMOTE_SWITCH_FAULT = "remote_switch_fault"
    REMOTE_STATE_UNKNOWN = "remote_state_unknown"
    ALREADY_OFF = "already_off"
    ALREADY_ON = "already_on"
    # Nothing was sent: the request could not go out.
    SIGN_IN_FAILED = "sign_in_failed"
    COULD_NOT_CONNECT = "could_not_connect"
    NOT_SENDABLE = "not_sendable"
    # The request went out without a proper answer (unknown, or reported anyway).
    NO_ANSWER_FROM_CLOUD = "no_answer_from_cloud"
    CLOUD_ERROR = "cloud_error"
    ANSWER_NOT_UNDERSTOOD = "answer_not_understood"
    # Refused by the cloud (failed).
    CLOUD_REFUSED = "cloud_refused"
    RATE_LIMITED = "rate_limited"
    SIGN_IN_REJECTED = "sign_in_rejected"
    # Accepted by the cloud, but the panel did not report the requested state.
    NOT_REPORTED = "not_reported"
    REPORTED_OTHER = "reported_other"
    WATCH_FAILED = "watch_failed"
    # list_panels only: the circuit cannot be switched remotely at all.
    NOT_REMOTE_CAPABLE = "not_remote_capable"


@dataclass(frozen=True)
class CircuitReport:
    """What became of one circuit command."""

    outcome: CircuitOutcome
    reason: CircuitReason | None = None
    http_status: int | None = None  # the cloud's answer, when a status caused the reason
    reached_cloud: bool = False  # the request was handed to the network
    after: Circuit | None = None  # the circuit as the last usable watch read showed it
    watched_seconds: float | None = None  # None when there was no watch
    watch_limit: float = 0.0  # seconds: how long a watch may run, as configured


# Why a live feed, and so a monitoring window, ended.
EndReason = Literal[
    "connection_lost",
    "silent",
    "sign_in_withdrawn",
    "token_renewed",
    "missed_change",
    "refused_message",
    "history_not_writable",
    "server_stopped",
    "stopped_unexpectedly",
]
# Where an observed change came from, as far as the brand's messages show.
Source = Literal["this_server", "cloud_client", "no_cloud_client"]


@dataclass(frozen=True)
class Alive:
    """A message arrived on the live feed (any message: it proves the feed alive)."""

    at: datetime


@dataclass(frozen=True)
class Observation:
    """A message about one device on the live feed, with only what it showed.

    It proves the feed alive too. ``source`` says where the change came from:
    ``this_server`` when it matches a command request this server sent moments before,
    ``cloud_client`` when another cloud client asked for it, ``no_cloud_client`` when
    it came without a cloud client.
    """

    at: datetime
    key: str
    source: Source
    on: bool | None = None
    brightness: int | None = None  # dimmers only
    speed: Speed | None = None  # fan-speed controllers only
    speed_exact: bool = True
    occupied: bool | None = None


class LiveFeedEnded(Exception):  # noqa: N818 (an ending, not an error)
    """The live feed ended, and why."""

    def __init__(self, reason: EndReason) -> None:
        super().__init__(reason)
        self.reason: EndReason = reason


class LiveFeedRefused(Exception):  # noqa: N818
    """The cloud refused the live feed's sign-in."""


class LiveFeedUnavailable(Exception):  # noqa: N818
    """The live feed could not be opened: a time limit, or a close before it was ready."""


class LiveFeed(Protocol):
    """One open live connection, subscribed to the devices it was opened for."""

    devices_not_monitored: int  # devices that cannot be subscribed

    @property
    def open(self) -> bool:
        """False once the feed has ended."""
        ...

    def __aiter__(self) -> AsyncIterator[Alive | Observation]:
        """Every message in arrival order; ends by raising ``LiveFeedEnded``."""
        ...

    def pending(self) -> list[Alive | Observation]:
        """The messages that have arrived and not been taken yet, taken now."""
        ...

    async def subscribe(self, devices: Sequence[Device]) -> None:
        """Also watch these devices (added since the feed opened)."""
        ...

    async def close(self) -> None:
        """Close the connection, within a short limit. Safe to call more than once."""
        ...


class Brand(Protocol):
    """A brand's cloud: reads, the device and circuit commands, and the live feed."""

    async def read_home(self) -> Home:
        """The rooms and the devices, read fresh."""
        ...

    async def read_panels(self) -> Panels:
        """The panels, their circuits and the draw readings, read fresh."""
        ...

    async def read_usage(self, view: View) -> Usage:
        """Usage for one view: whole home, each panel, each metered circuit."""
        ...

    async def run_command(
        self,
        instructions: Sequence[tuple[Device, Instruction]],
        before_first_request: Callable[[], None],
    ) -> CommandReport:
        """Send each device its instruction, in this order, and return as soon as the
        cloud has answered the last request (or it has failed). Never resends, and
        waits for nothing else. Each request is noted in the command journal just
        before it is handed to the network; a journal that cannot be written changes
        nothing here.

        *before_first_request* is called once, just before the first request is handed
        to the network (the command cap counts the command then). Devices refused
        offline or skipped are never passed in. Raises ``HomeError`` only before anything
        is sent; from then on every failure is an outcome.
        """
        ...

    async def switch_circuit(
        self,
        panel: Panel,
        circuit: Circuit,
        direction: Direction,
        before_first_request: Callable[[], None],
    ) -> CircuitReport:
        """Send *circuit* (from a fresh read of *panel*) the one request that switches it
        *direction*, never twice, then read its panel's circuits about once a second, for a
        bounded time, until the panel reports the requested state or another one.

        Eligibility is decided by the caller. *before_first_request* is called just before
        the request is handed to the network (the command cap counts it then). Nothing is
        journaled and nothing uses the live feed. Raises ``HomeError`` only before
        anything is sent (``INTERNAL`` for a circuit without a switching key); from then
        on every failure is an outcome.
        """
        ...

    def sign_in_wait(self) -> float:
        """Seconds until the recorder may cause another sign-in after a failed one (any
        read may sign in), on a monotonic clock; 0 when none failed lately."""
        ...

    async def open_live_feed(self, devices: Sequence[Device]) -> LiveFeed:
        """Open the live connection, sign in and subscribe to *devices*. Only the
        recording process calls this. Raises ``LiveFeedRefused`` or
        ``LiveFeedUnavailable``."""
        ...

    async def close(self) -> None:
        """Release the connection."""
        ...
