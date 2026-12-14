"""A metered circuit's state in brand-neutral words, and whether it can be switched now.

Shared by ``list_panels`` and the two circuit tools, so that what the list says can be
switched is exactly what a circuit tool would send. Built from the brand records'
neutral fields only.
"""

from __future__ import annotations

from typing import Any

from leviton_mcp.brand import Circuit, CircuitReason, Direction, Panel

CIRCUIT_STATE_NOTE = (
    "state on: the handle is on and, for a circuit that can be switched remotely, so is its "
    "remote switch. remotely_off: switched off remotely; its handle at the panel still shows "
    "on, so it looks on at the panel, and it must not be treated as safe to work on. "
    "off_at_panel: its handle is off; it can only be switched on at the panel. tripped: it "
    "switched itself off (see trip_cause); it can only be reset at the panel. not_reporting "
    "and unknown: the panel does not report a usable state. All of this is as the panel last "
    "reported it to the cloud."
)

_HANDLE_REASONS = {
    "tripped": CircuitReason.TRIPPED,
    "off": CircuitReason.OFF_AT_PANEL,
    "not_reporting": CircuitReason.NOT_REPORTING,
}
_REMOTE_REASONS = {
    "pending_on": CircuitReason.REMOTE_SWITCH_BUSY,
    "pending_off": CircuitReason.REMOTE_SWITCH_BUSY,
    "failed_on": CircuitReason.REMOTE_SWITCH_FAULT,
    "failed_off": CircuitReason.REMOTE_SWITCH_FAULT,
    "error": CircuitReason.REMOTE_SWITCH_FAULT,
    "overvoltage": CircuitReason.REMOTE_SWITCH_FAULT,
}


def state_record(circuit: Circuit) -> dict[str, Any] | None:
    """The circuit state record shown to clients; None for a circuit that is not metered."""
    if circuit.state is None:
        return None
    record: dict[str, Any] = {"state": circuit.state, "handle": circuit.handle}
    if circuit.remote_capable:
        record["remote"] = circuit.remote
    if circuit.handle == "tripped":
        record["trip_cause"] = circuit.trip_cause
    return record


def not_sent_reason(panel: Panel, circuit: Circuit, direction: Direction) -> CircuitReason | None:
    """Why nothing would be sent to switch this remote-capable circuit *direction* now,
    checked in a fixed order; None when the request would be sent. Every case that sends
    is one seen in the live test: the handle on, and the remote switch on (to switch off)
    or off (to switch on)."""
    if not panel.online:
        return CircuitReason.PANEL_OFFLINE
    if circuit.locked:
        return CircuitReason.LOCKED
    if circuit.handle != "on":
        return _HANDLE_REASONS.get(circuit.handle or "", CircuitReason.STATE_UNKNOWN)
    if circuit.remote in _REMOTE_REASONS:
        return _REMOTE_REASONS[circuit.remote]
    if circuit.remote == "off":
        return CircuitReason.ALREADY_OFF if direction == "off" else None
    if circuit.remote == "on":
        return CircuitReason.ALREADY_ON if direction == "on" else None
    return CircuitReason.REMOTE_STATE_UNKNOWN


def switching_now(panel: Panel, circuit: Circuit) -> dict[str, Any]:
    """For ``list_panels``: the direction a circuit tool would send now (``can_switch``), or
    why neither (``cannot_switch_reason``). A circuit the brand gives no switching key for
    cannot be switched by this server at all (the tool refuses it), so it is listed as not
    remote-capable."""
    if not circuit.remote_capable or circuit.switching_key is None:
        return {"can_switch": None, "cannot_switch_reason": CircuitReason.NOT_REMOTE_CAPABLE}
    for direction in ("off", "on"):
        if not_sent_reason(panel, circuit, direction) is None:
            return {"can_switch": direction}
    return {"can_switch": None, "cannot_switch_reason": not_sent_reason(panel, circuit, "off")}
