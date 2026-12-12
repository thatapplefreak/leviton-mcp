"""The one internal interface between the tools and a brand's cloud, and the records it returns.

Everything here is brand-neutral. A brand implementation turns its own records into
these, and raises only ``HomeError`` with a fixed message. Keys are opaque and are
never shown to clients. Kind overrides, name matching, filtering and the wording of
results sit above this interface, in the tool surface.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

Kind = Literal["light", "fan", "appliance", "open_flame_appliance"]
KINDS: tuple[Kind, ...] = ("light", "fan", "appliance", "open_flame_appliance")
Control = Literal["on_off", "dimmer", "fan_speeds"]
Speed = Literal["low", "medium", "high", "max"]
View = Literal["day", "7_days", "30_days", "12_months"]
Outcome = Literal["confirmed", "unconfirmed", "refused_offline", "skipped", "failed", "not_sent"]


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
class Change:
    """What one device is to be given by a command.

    ``power_on`` and ``power_off`` take no value. ``brightness`` takes a value already
    kept within the light's range, and ``speed`` a speed. ``then_turn_on`` asks for the
    device to be turned on after the brightness or speed: the tool layer decides it from
    the fresh read.
    """

    what: Literal["power_on", "power_off", "brightness", "speed"]
    brightness: int | None = None
    speed: Speed | None = None
    then_turn_on: bool = False


@dataclass(frozen=True)
class DeviceOutcome:
    """What became of one device in a command."""

    outcome: Outcome
    reason: str | None = None
    http_status: int | None = None  # the cloud's answer, for a failure
    turn_on_sent: bool = False  # a request to turn the device on was sent
    reached_cloud: bool = False  # at least one request was sent


@dataclass(frozen=True)
class CommandReport:
    outcomes: tuple[DeviceOutcome, ...]  # one per device, in the order given
    live_connection: bool  # whether the live connection opened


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

    async def run_command(self, changes: Sequence[tuple[Device, Change]]) -> CommandReport:
        """Send each device its change, in this order, and wait a few seconds for each
        device's own message. Never resends.

        Devices refused offline or skipped are never passed in. Raises ``HomeError``
        only before anything is sent; from then on every failure is an outcome.
        """
        ...

    async def close(self) -> None:
        """Release the connection."""
        ...
