"""What the read tools do, in brand-neutral terms: name matching, kind overrides,
filtering and the shape of each result.

Results are built only from the brand records' neutral fields: no brand key ever
reaches a client. Names must match exactly with case ignored; on a mismatch the
error lists the real names and nothing is substituted.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from leviton_mcp import errors
from leviton_mcp.brand import Brand, Circuit, Device, Kind, Panel, Panels, Record, UsageRow, View
from leviton_mcp.circuit_states import CIRCUIT_STATE_NOTE, state_record, switching_now
from leviton_mcp.config import Settings
from leviton_mcp.errors import HomeError
from leviton_mcp.kind_overrides import load_kind_overrides

STATE_NOTE = "State is what the cloud last recorded. Offline devices show their last known state."
SPEED_NOTE = "The fan was last recorded between two speeds; this is the nearest speed."
NOT_METERED_NOTE = (
    "Circuits that are not metered have no figures of their own. Nothing is estimated for them."
)
FRESHNESS = (
    "As recent as each panel's last reported change. The cloud gives no time for that "
    "change, and a draw that has not changed may not have been reported for a while."
)
# Live check (2026-12): on a loaded two-pole circuit the second leg read no current and no
# power, so whether the two legs add up to the circuit's draw could not be settled.
TWO_POLE_NOTE = (
    "A two-pole circuit: watts is the sum of the two legs as reported. Whether that is the "
    "circuit's full draw is not confirmed."
)
NO_READING_NOTE = (
    "No draw has been reported for this circuit, so there is no figure. Nothing is estimated."
)
NO_RATE_NOTE = "No electricity rate is saved in the brand's app, so there are no cost figures."
# Live check (2026-12): in December the calendar year and the 12 months ending this
# month are the same months, so which one the cloud gives is not known yet.
TWELVE_MONTHS = (
    "Up to 12 months by month, ending with this month. Whether these are the calendar "
    "year or the 12 months ending this month is not confirmed."
)
VIEW_DESCRIPTIONS: dict[str, str] = {
    "day": "Today by hour, up to this hour.",
    "7_days": "The 7 days before today, by day.",
    "30_days": "The 30 days before today, by day.",
    "12_months": TWELVE_MONTHS,
}
# A kind filter value, and the kinds it includes. An open-flame appliance is an
# appliance, so "appliance" includes them; "open_flame_appliance" narrows to them.
KIND_FILTERS: dict[str, frozenset[Kind]] = {
    "light": frozenset({"light"}),
    "fan": frozenset({"fan"}),
    "appliance": frozenset({"appliance", "open_flame_appliance"}),
    "open_flame_appliance": frozenset({"open_flame_appliance"}),
}


def folded(name: str) -> str:
    return name.strip().casefold()


def listing(names: Iterable[str]) -> str:
    unique = sorted(set(names), key=str.casefold)
    return ", ".join(unique) if unique else "(none)"


def _required_name(value: str | None, what: str) -> str | None:
    if value is None:
        return None
    if not value.strip():
        raise HomeError(errors.INVALID_ARGUMENT, f"The {what} name is empty.")
    return value


class Reads:
    """The five read tools, over one brand."""

    def __init__(self, brand: Brand, settings: Settings) -> None:
        self._brand = brand
        self._settings = settings

    # --- devices -----------------------------------------------------------------------

    async def _devices(self, room: str | None) -> tuple[list[dict[str, Any]], list[str], list[str]]:
        """Shaped devices in *room* (all rooms when None), all room names, and the
        override names that match no device."""
        room = _required_name(room, "room")
        overrides = load_kind_overrides(self._settings.kind_overrides_path)
        home = await self._brand.read_home()
        if room is not None and folded(room) not in {folded(r) for r in home.rooms}:
            raise HomeError(
                errors.UNKNOWN_ROOM,
                f"No room is named {room!r}. The rooms are: {listing(home.rooms)}.",
            )
        device_names = {folded(d.name) for d in home.devices}
        unmatched = sorted(
            (o.name for key, o in overrides.items() if key not in device_names), key=str.casefold
        )
        shaped = [
            _device_result(d, overrides.get(folded(d.name)))
            for d in sorted(home.devices, key=lambda d: (d.room.casefold(), d.name.casefold()))
            if room is None or folded(d.room) == folded(room)
        ]
        return shaped, sorted(home.rooms, key=str.casefold), unmatched

    async def list_devices(self, room: str | None, kind: str | None) -> dict[str, Any]:
        devices, rooms, unmatched = await self._devices(room)
        if kind is not None:
            devices = [d for d in devices if d["kind"] in KIND_FILTERS[kind]]
        return {
            "devices": devices,
            "count": len(devices),
            "rooms": rooms,
            "unmatched_kind_overrides": unmatched,
            "note": STATE_NOTE,
        }

    async def what_is_on(self, room: str | None) -> dict[str, Any]:
        devices, _, _ = await self._devices(room)
        on = [d for d in devices if d["state"] == "on"]
        return {
            "devices": on,
            "count": len(on),
            "offline_devices": sum(1 for d in devices if not d["online"]),
            "note": STATE_NOTE,
        }

    # --- panels ------------------------------------------------------------------------

    async def _panels(self) -> Panels:
        panels = await self._brand.read_panels()
        if not panels.panels:
            raise HomeError(errors.NO_DATA, "The home has no panel.")
        return panels

    async def list_panels(self) -> dict[str, Any]:
        panels = await self._panels()
        return {
            "panels": [
                {
                    "name": p.name,
                    "online": p.online,
                    "measures_whole_home": p.measures_whole_home,
                    "circuits": [
                        _circuit_result(p, c) for c in sorted(p.circuits, key=lambda c: c.position)
                    ],
                }
                for p in panels.panels
            ],
            "note": NOT_METERED_NOTE,
            "state_note": CIRCUIT_STATE_NOTE,
        }

    async def usage(self, view: View, panel: str | None, circuit: str | None) -> dict[str, Any]:
        panel, circuit = _required_name(panel, "panel"), _required_name(circuit, "circuit")
        covers: dict[str, Any] = {"covers": "whole_home"}
        key = None
        if panel is not None or circuit is not None:
            chosen_panel, chosen_circuit = _resolve(await self._panels(), panel, circuit)
            if chosen_circuit is not None:
                covers = {
                    "covers": "circuit",
                    "panel": chosen_panel.name,
                    "circuit": chosen_circuit.name,
                }
                key = ("circuit", chosen_circuit.key)
            else:
                covers = {"covers": "panel", "panel": chosen_panel.name}
                key = ("panel", chosen_panel.key)
        usage = await self._brand.read_usage(view)
        if key is None:
            rows = usage.whole_home
        else:
            source = usage.circuits if key[0] == "circuit" else usage.panels
            if key[1] not in source:
                raise HomeError(
                    errors.NO_DATA, "There are no usage figures for that panel or circuit."
                )
            rows = source[key[1]]
        result: dict[str, Any] = {
            **covers,
            "view": {"name": view, "description": VIEW_DESCRIPTIONS[view]},
            "time_zone": usage.time_zone,
            "rate_per_kwh": usage.rate,
            "rows": [_usage_row(r, usage.rate) for r in rows],
            "total_kwh": round(sum(r.kwh for r in rows), 3),
            "total_cost": None if usage.rate is None else round(sum(r.cost for r in rows), 2),
        }
        if usage.rate is None:
            result["cost_note"] = NO_RATE_NOTE
        return result

    async def current_draw(self, panel: str | None, circuit: str | None) -> dict[str, Any]:
        panel, circuit = _required_name(panel, "panel"), _required_name(circuit, "circuit")
        panels = await self._panels()
        result: dict[str, Any] = {}
        if panel is None and circuit is None:
            whole: dict[str, Any] = {"watts": panels.whole_home_watts}
            if panels.whole_home_watts is None:
                whole["reason"] = panels.whole_home_reason
            result["whole_home"] = whole
            in_scope = list(panels.panels)
            chosen = [(p, c) for p in in_scope for c in p.circuits if c.metered]
        else:
            chosen_panel, chosen_circuit = _resolve(panels, panel, circuit)
            in_scope = [chosen_panel]
            if chosen_circuit is not None:
                chosen = [(chosen_panel, chosen_circuit)]
            else:
                chosen = [(chosen_panel, c) for c in chosen_panel.circuits if c.metered]
        circuits = [_draw_result(p, c) for p, c in chosen]
        circuits.sort(key=lambda c: (c["watts"] is None, -(c["watts"] or 0)))
        result["circuits"] = circuits
        result["panels_offline"] = [p.name for p in in_scope if not p.online]
        result["freshness"] = FRESHNESS
        return result


def record_result(record: Record) -> dict[str, Any]:
    """A device's state as shown to clients, by list_devices and in command results alike:
    on or off, a dimmer's brightness while it is on, and a fan's speed whether it is on or
    off (the speed turning it on uses)."""
    result: dict[str, Any] = {"state": "on" if record.on else "off"}
    if record.on and record.brightness is not None:
        result["brightness"] = record.brightness
    if record.speed is not None:
        result["speed"] = record.speed
        if not record.speed_exact:
            result["speed_note"] = SPEED_NOTE
    return result


def _device_result(device: Device, override: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "name": device.name,
        "room": device.room,
        "kind": override.kind if override else device.kind,
        "kind_source": "override" if override else "icon" if device.kind_from_icon else "default",
        "online": device.online,
        **record_result(device.record()),
        "control": device.control,
    }
    if device.control == "dimmer" and device.brightness_range is not None:
        low, high = device.brightness_range
        result["brightness_range"] = {"min": low, "max": high}
    return result


def _circuit_result(panel: Panel, circuit: Circuit) -> dict[str, Any]:
    """One circuit in list_panels: a metered circuit also shows its state record and
    whether a circuit tool would send a request for it now."""
    result: dict[str, Any] = {
        "name": circuit.name,
        "position": circuit.position,
        "poles": circuit.poles,
        "rated_amps": circuit.rated_amps,
        "metered": circuit.metered,
    }
    state = state_record(circuit)
    if state is not None:
        result.update(state)
        result.update(switching_now(panel, circuit))
    return result


def _draw_result(panel: Panel, circuit: Circuit) -> dict[str, Any]:
    result: dict[str, Any] = {"panel": panel.name, "name": circuit.name, "watts": circuit.watts}
    if circuit.leg_watts is not None:
        result["legs_watts"] = list(circuit.leg_watts)
    if circuit.watts is None:
        result["watts_note"] = NO_READING_NOTE
    elif circuit.leg_watts is not None:
        result["watts_note"] = TWO_POLE_NOTE
    return result


def _usage_row(row: UsageRow, rate: float | None) -> dict[str, Any]:
    return {
        "start": row.start,
        "kwh": round(row.kwh, 3),
        "cost": None if rate is None else round(row.cost, 2),
    }


def _resolve(
    panels: Panels, panel: str | None, circuit: str | None
) -> tuple[Panel, Circuit | None]:
    """The panel and circuit named, for the energy reads. A circuit that is not metered
    is refused: it has no figures of its own."""
    found_panel, found = find_circuit(panels, panel, circuit)
    if found is not None and not found.metered:
        raise HomeError(
            errors.NOT_METERED,
            f"Circuit {found.name!r} is not metered, so it has no figures of its own. "
            "Nothing is estimated.",
        )
    return found_panel, found


def find_circuit(
    panels: Panels, panel: str | None, circuit: str | None, *, metered_only: bool = False
) -> tuple[Panel, Circuit | None]:
    """The panel and circuit named, matched exactly with case ignored, over every panel or
    only the one named; with no circuit, the panel named (or the first).

    With *metered_only* (the circuit tools), a wrong name lists only the metered circuits:
    only those can be switched, and a long list of unnamed ordinary positions would hide
    them.
    """
    candidates = list(panels.panels)
    if panel is not None:
        candidates = [p for p in panels.panels if folded(p.name) == folded(panel)]
        if not candidates:
            names = listing(p.name for p in panels.panels)
            raise HomeError(
                errors.UNKNOWN_PANEL, f"No panel is named {panel!r}. The panels are: {names}."
            )
        if len(candidates) > 1:
            raise HomeError(errors.AMBIGUOUS_NAME, f"More than one panel is named {panel!r}.")
    if circuit is None:
        return candidates[0], None
    matches = [(p, c) for p in candidates for c in p.circuits if folded(c.name) == folded(circuit)]
    if not matches:
        where = f" in {candidates[0].name}" if panel is not None else ""
        if metered_only:
            names = listing(c.name for p in candidates for c in p.circuits if c.metered)
            there = " there" if panel is not None else ""
            message = (
                f"No circuit{where} is named {circuit!r}. The metered circuits{there} are: "
                f"{names}. list_panels shows every circuit and which can be switched."
            )
        else:
            names = listing(c.name for p in candidates for c in p.circuits)
            message = f"No circuit{where} is named {circuit!r}. The circuits are: {names}."
        raise HomeError(errors.UNKNOWN_CIRCUIT, message)
    if len(matches) > 1:
        panel_names = list(dict.fromkeys(p.name for p, _ in matches))
        if len(panel_names) > 1:
            raise HomeError(
                errors.AMBIGUOUS_NAME,
                f"A circuit named {circuit!r} is in more than one panel: "
                f"{', '.join(panel_names)}. Name the panel too.",
            )
        raise HomeError(
            errors.AMBIGUOUS_NAME,
            f"More than one circuit in {panel_names[0]} is named {circuit!r}. Rename one in "
            "the brand's app.",
        )
    return matches[0]
