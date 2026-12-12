"""The one internal interface between the tools and a brand's cloud, and the records it returns.

Everything here is brand-neutral. A brand implementation turns its own records into
these, and raises only ``HomeError`` with a fixed message. Keys are opaque and are
never shown to clients. Kind overrides, name matching, filtering and the wording of
results sit above this interface, in the tool surface.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

Kind = Literal["light", "fan", "appliance", "open_flame_appliance"]
KINDS: tuple[Kind, ...] = ("light", "fan", "appliance", "open_flame_appliance")
Control = Literal["on_off", "dimmer", "fan_speeds"]
Speed = Literal["low", "medium", "high", "max"]
View = Literal["day", "7_days", "30_days", "12_months"]
Outcome = Literal["accepted", "unknown", "refused_offline", "skipped", "failed", "not_sent"]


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

    def record(self) -> Record:
        """The device's state as the cloud recorded it."""
        return Record(self.on, self.brightness, self.speed, self.speed_exact)


@dataclass(frozen=True)
class Home:
    rooms: tuple[str, ...]
    devices: tuple[Device, ...]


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


class Brand(Protocol):
    """A brand's cloud: reads, and one command operation."""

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
        waits for nothing else.

        *before_first_request* is called once, just before the first request is handed
        to the network (the command cap counts the command then). Devices refused
        offline or skipped are never passed in. Raises ``HomeError`` only before anything
        is sent; from then on every failure is an outcome.
        """
        ...

    async def close(self) -> None:
        """Release the connection."""
        ...
