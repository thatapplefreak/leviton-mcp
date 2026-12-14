"""What the command tools do, in brand-neutral terms: argument checks, the cap, the
command lock, finding the target, each device's plan, the flame warning and the shape
of every result.

A command reads the home fresh, matches names exactly with case ignored, refuses
devices the cloud shows offline, and hands the brand one instruction per device. The brand
sends only confirmed requests, never resends, and returns as soon as the cloud has
answered. A result says what the cloud accepted and what it records, never that a device
changed (``docs/adr/0004``). Once anything has been sent the tool returns a result, never
an error, so that what was sent is never hidden.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from leviton_mcp import errors
from leviton_mcp.brand import (
    KINDS,
    NOT_READABLE,
    Brand,
    Device,
    DeviceOutcome,
    Home,
    Instruction,
    Kind,
    Speed,
)
from leviton_mcp.command_cap import CommandCap
from leviton_mcp.config import Settings
from leviton_mcp.errors import HomeError
from leviton_mcp.kind_overrides import KindOverride, load_kind_overrides
from leviton_mcp.times import Clock
from leviton_mcp.tools import KIND_FILTERS, folded, listing, record_result

CommandName = Literal["turn_on", "turn_off", "set_brightness", "set_speed"]

FORMS = (
    "Give one of: `device`; `device` and `room` (for two devices with the same name); "
    "`kind` and `room`; or `kind` alone for the whole home."
)
# Each note is given only when an outcome or flag it describes occurred, and says no more
# than is known for it.
ACCEPTED_NOTE = (  # accepted
    "accepted means the cloud accepted every request sent for the device, and recorded is "
    "the device's state as the cloud's answer records it. The cloud records a command as soon "
    "as it accepts it, so neither shows whether the device itself acted on it, and "
    "list_devices shows the same record. Tell the owner the command was accepted, not that "
    "the device changed. If the owner needs to be sure, they can check the device. Do not "
    "resend on your own."
)
SAME_STATE_NOTE = (  # same_state
    "same_state means the cloud's record already showed the requested state before the "
    "command (see before). The request was still sent, because the record can be out of "
    "date. It does not show what the device itself was doing."
)
RECORD_DIFFERS_NOTE = (  # record_differs
    "For the devices accepted with record_differs, the cloud accepted every request, but its "
    "answer records a different state from the one requested (see recorded). Tell the owner. "
    "Do not resend on your own."
)
RECORD_NOT_READABLE_NOTE = (  # record_not_readable
    "For the devices accepted with record_not_readable, the cloud accepted every request, but "
    "its answer could not be read, so what the cloud now records is not known. Read the "
    "device's state with list_devices, and tell the owner. Do not resend on your own."
)
UNKNOWN_NOTE = (  # unknown
    "For the devices marked unknown, a request was sent but the cloud did not answer it "
    "(no_answer_from_cloud) or answered with an error of its own (cloud_error), so whether "
    "it was applied is not known. list_devices shows whether the cloud recorded it: read it "
    "before sending another command, and tell the owner. Do not resend on your own."
)
UNKNOWN_NOTE_ALL = (  # unknown, when answer_not_understood occurred
    "For the devices marked unknown, a request was sent but the cloud did not answer it "
    "(no_answer_from_cloud), answered with an error of its own (cloud_error), or answered "
    "with a status this server does not understand (answer_not_understood, see "
    "http_status), so whether it was applied is not known. list_devices shows whether the "
    "cloud recorded it: read it before sending another command, and tell the owner. Do not "
    "resend on your own."
)
COULD_NOT_CONNECT_NOTE = (  # could_not_connect
    "The server could not connect to the cloud, so the request that failed to connect was "
    "not sent and changed nothing, and nothing was sent to the devices marked not_sent. "
    "The home's or the server's internet connection may be down: tell the owner."
)
OFFLINE_NOTE = "The cloud shows these devices offline, so nothing was sent to them."
NOT_SENT_NOTES = {
    "rate_limited": "The cloud started limiting requests",
    "sign_in_rejected": "The cloud rejected the sign-in for a request",
    "no_answer_from_cloud": "The cloud did not answer a request",
    "cloud_error": "The cloud answered a request with an error of its own",
    "answer_not_understood": "The cloud gave an answer this server does not understand",
    "sign_in_failed": "The server could not sign in to send a request",
    "could_not_connect": "The server could not connect to the cloud",
    "not_sendable": "The server could not send a request (see the server log)",
}
# The per-device notes when the brightness or speed was accepted and the request to turn
# the device on then was not.
TURN_ON_NOTES = {
    "power_on_refused": "The cloud accepted the {level}, but refused the request to turn "
    "the device on.",
    "turn_on_not_sent": "The cloud accepted the {level}, but the request to turn the device "
    "on could not be sent.",
    "unknown": "The cloud accepted the {level}, but whether it applied the request to turn "
    "the device on is not known.",
}
OUTCOME_ORDER = ("accepted", "unknown", "refused_offline", "skipped", "failed", "not_sent")
KIND_WORDS: dict[str, str] = {
    "light": "a light",
    "fan": "a fan",
    "appliance": "an appliance",
    "open_flame_appliance": "an open-flame appliance",
}
FULL_RANGE = (1, 100)


class CommandResult(dict[str, Any]):
    """A command's result, with the counts line for the server log."""

    log_detail: str = ""


def effective_kind(device: Device, overrides: Mapping[str, KindOverride]) -> Kind:
    """The device's kind after the kind override."""
    override = overrides.get(folded(device.name))
    return override.kind if override else device.kind


def _name_text(names: list[str]) -> str:
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


@dataclass
class _Plan:
    device: Device
    kind: Kind
    instruction: Instruction | None = None
    outcome: DeviceOutcome | None = None
    brightness_note: str | None = None


# A device's plan: its instruction, or the outcome that means nothing is sent to it.
Planner = Callable[[Device, Kind], tuple[Instruction | None, DeviceOutcome | None, str | None]]


class Commands:
    """The four device command tools, over one brand. One command runs at a time."""

    def __init__(
        self,
        brand: Brand,
        settings: Settings,
        clock: Clock,
        *,
        lock: asyncio.Lock | None = None,
        cap: CommandCap | None = None,
    ) -> None:
        """*lock* and *cap* are shared with the circuit commands when given."""
        self._brand = brand
        self._settings = settings
        self._lock = lock or asyncio.Lock()
        self._cap = cap or CommandCap(clock)

    async def turn_on(
        self, device: str | None, room: str | None, kind: str | None
    ) -> CommandResult:
        return await self._run(
            "turn_on", device, room, kind, None, lambda d, k: (Instruction("power_on"), None, None)
        )

    async def turn_off(
        self, device: str | None, room: str | None, kind: str | None
    ) -> CommandResult:
        return await self._run(
            "turn_off",
            device,
            room,
            kind,
            None,
            lambda d, k: (Instruction("power_off"), None, None),
        )

    async def set_brightness(
        self, device: str | None, room: str | None, kind: str | None, brightness: Any
    ) -> CommandResult:
        if (
            isinstance(brightness, bool)
            or not isinstance(brightness, (int, float))
            or not float(brightness).is_integer()
            or not 1 <= brightness <= 100
        ):
            raise HomeError(
                errors.INVALID_ARGUMENT, "Brightness must be a whole number from 1 to 100."
            )
        requested = int(brightness)

        def plan(
            target: Device, _: Kind
        ) -> tuple[Instruction | None, DeviceOutcome | None, str | None]:
            if target.control != "dimmer":
                return None, DeviceOutcome("skipped", "cannot_dim"), None
            value, note = _within_range(target, requested)
            return Instruction("brightness", brightness=value), None, note

        return await self._run(
            "set_brightness", device, room, kind, {"brightness": requested}, plan
        )

    async def set_speed(
        self, device: str | None, room: str | None, kind: str | None, speed: Speed
    ) -> CommandResult:
        def plan(
            target: Device, _: Kind
        ) -> tuple[Instruction | None, DeviceOutcome | None, str | None]:
            if target.control != "fan_speeds":
                return None, DeviceOutcome("skipped", "no_speeds"), None
            return Instruction("speed", speed=speed), None, None

        return await self._run("set_speed", device, room, kind, {"speed": speed}, plan)

    # --- the steps of every command ---------------------------------------------------

    async def _run(
        self,
        command: CommandName,
        device: str | None,
        room: str | None,
        kind: str | None,
        requested: dict[str, Any] | None,
        planner: Planner,
    ) -> CommandResult:
        _check_form(command, device, room, kind)
        async with self._lock:
            self._cap.check()
            overrides = load_kind_overrides(self._settings.kind_overrides_path)
            home = await self._brand.read_home()
            target, devices = _resolve(home, overrides, device, room, kind)
            plans = [_Plan(d, effective_kind(d, overrides)) for d in devices]
            for plan in plans:
                if device is not None:
                    _refuse_if_unsupported(command, plan)
                if not plan.device.online:
                    plan.outcome = DeviceOutcome("refused_offline")
                    continue
                plan.instruction, plan.outcome, plan.brightness_note = planner(
                    plan.device, plan.kind
                )
            to_send = [p for p in plans if p.instruction is not None]
            stopped_by = None
            if to_send:
                # The cap counts the command only once a request is about to go out.
                report = await self._brand.run_command(
                    [(p.device, p.instruction) for p in to_send if p.instruction is not None],
                    self._cap.record,
                )
                for plan, outcome in zip(to_send, report.outcomes, strict=True):
                    plan.outcome = outcome
                stopped_by = report.stopped_by
        return _result(command, target, requested, plans, stopped_by)


ALLOWED_KINDS: dict[CommandName, tuple[str, ...]] = {
    "turn_on": tuple(KINDS),
    "turn_off": tuple(KINDS),
    "set_brightness": ("light",),
    "set_speed": ("fan",),
}


def _check_form(
    command: CommandName, device: str | None, room: str | None, kind: str | None
) -> None:
    if kind is not None and kind not in ALLOWED_KINDS[command]:
        raise HomeError(
            errors.INVALID_ARGUMENT,
            f"{command} takes the kind {', '.join(ALLOWED_KINDS[command])} only.",
        )
    for value, what in ((device, "device"), (room, "room")):
        if value is not None and not value.strip():
            raise HomeError(errors.INVALID_ARGUMENT, f"The {what} name is empty. {FORMS}")
    if (device is None) == (kind is None):
        problem = "Give a device or a kind, not both." if device else "Nothing was named."
        raise HomeError(errors.INVALID_ARGUMENT, f"{problem} {FORMS}")


def _resolve(
    home: Home,
    overrides: Mapping[str, KindOverride],
    device: str | None,
    room: str | None,
    kind: str | None,
) -> tuple[dict[str, Any], list[Device]]:
    """The target as shown in the result, and its devices in room-then-name order."""
    found_room = None
    if room is not None:
        found_room = next((r for r in home.rooms if folded(r) == folded(room)), None)
        if found_room is None:
            raise HomeError(
                errors.UNKNOWN_ROOM,
                f"No room is named {room!r}. The rooms are: {listing(home.rooms)}.",
            )
    in_room = [d for d in home.devices if room is None or folded(d.room) == folded(room)]
    in_room.sort(key=lambda d: (d.room.casefold(), d.name.casefold()))
    if device is not None:
        matches = [d for d in in_room if folded(d.name) == folded(device)]
        if not matches:
            where = f" in {found_room}" if found_room else ""
            raise HomeError(
                errors.UNKNOWN_DEVICE,
                f"No device{where} is named {device!r}. The devices{' there' if where else ''} "
                f"are: {listing(d.name for d in in_room)}.",
            )
        if len(matches) > 1:
            rooms = list(dict.fromkeys(d.room for d in matches))
            if len(rooms) > 1:
                raise HomeError(
                    errors.AMBIGUOUS_NAME,
                    f"More than one device is named {device!r}, in: {', '.join(rooms)}. "
                    "Name the room too.",
                )
            count = "Two" if len(matches) == 2 else str(len(matches))
            raise HomeError(
                errors.AMBIGUOUS_NAME,
                f"{count} devices in {rooms[0]} are named {device!r}. "
                "Rename one in the brand's app.",
            )
        (match,) = matches
        return {"device": match.name, "room": match.room}, matches
    included = KIND_FILTERS[kind or ""]
    chosen = [d for d in in_room if effective_kind(d, overrides) in included]
    if not chosen:
        present = {effective_kind(d, overrides) for d in in_room}
        kinds = ", ".join(k for k in KINDS if k in present) or "none, it has no devices"
        where = f"in {found_room}" if found_room else "in the home"
        raise HomeError(
            errors.NO_MATCHING_DEVICES,
            f"No device {where} is {KIND_WORDS[kind]}. The kinds there are: {kinds}.",
        )
    return {"kind": kind, "room": found_room}, chosen


def _refuse_if_unsupported(command: CommandName, plan: _Plan) -> None:
    """A named device that cannot take this command: a mistake in the request."""
    name, kind, control = plan.device.name, plan.kind, plan.device.control
    if command == "set_brightness":
        if kind != "light":
            raise HomeError(
                errors.UNSUPPORTED,
                f"{name!r} is {KIND_WORDS[kind]}; brightness is only for lights.",
            )
        if control != "dimmer":
            raise HomeError(
                errors.UNSUPPORTED, f"{name!r} turns only on and off; it has no brightness."
            )
    elif command == "set_speed":
        if kind != "fan":
            raise HomeError(
                errors.UNSUPPORTED, f"{name!r} is {KIND_WORDS[kind]}; speed is only for fans."
            )
        if control != "fan_speeds":
            raise HomeError(
                errors.UNSUPPORTED, f"{name!r} turns only on and off; it has no speeds."
            )


def _within_range(device: Device, requested: int) -> tuple[int, str | None]:
    """The brightness to send, moved into the light's own range, and a note when it
    differs from the request or the range is not known."""
    own = device.brightness_range
    if own is not None:
        low, high = max(own[0], FULL_RANGE[0]), min(own[1], FULL_RANGE[1])
    if own is None or low > high:
        note = (
            f"{device.name}'s own brightness range is not known, so the full range "
            f"{FULL_RANGE[0]} to {FULL_RANGE[1]} was used."
        )
        return requested, note
    value = min(max(requested, low), high)
    if value == requested:
        return value, None
    return value, (
        f"{device.name} allows brightness {low} to {high}, so {requested} was set to {value}."
    )


def _result(
    command: CommandName,
    target: dict[str, Any],
    requested: dict[str, Any] | None,
    plans: list[_Plan],
    stopped_by: str | None,
) -> CommandResult:
    entries = []
    flames = []
    for plan in plans:
        outcome = plan.outcome or DeviceOutcome("not_sent")
        entry: dict[str, Any] = {
            "name": plan.device.name,
            "room": plan.device.room,
            "kind": plan.kind,
            "outcome": outcome.outcome,
        }
        if outcome.reason:
            entry["reason"] = outcome.reason
        if outcome.http_status is not None:
            entry["http_status"] = outcome.http_status
        entry["before"] = record_result(plan.device.record())
        if outcome.recorded is not None:
            recorded = outcome.recorded
            entry["recorded"] = None if recorded == NOT_READABLE else record_result(recorded)
        order = plan.instruction
        if order is not None and outcome.reached_cloud:
            if plan.device.record().shows(order):
                entry["same_state"] = True
            if order.what == "brightness":
                entry["brightness_set"] = order.brightness
                if plan.brightness_note:
                    entry["brightness_note"] = plan.brightness_note
            elif order.what == "speed":
                entry["speed_set"] = order.speed
            if outcome.level_accepted:
                key = "unknown" if outcome.outcome == "unknown" else outcome.reason or ""
                if key in TURN_ON_NOTES:
                    entry["note"] = TURN_ON_NOTES[key].format(level=order.what)
        if command == "turn_on" and plan.kind == "open_flame_appliance" and outcome.turn_on_sent:
            entry["flame_warning"] = True
            flames.append(plan.device.name)
        entries.append(entry)
    occurred = [e["outcome"] for e in entries]
    counts = {o: occurred.count(o) for o in OUTCOME_ORDER if o in occurred}
    reasons = {e.get("reason") for e in entries}
    result = CommandResult(command=command, target=target)
    if requested is not None:
        result["requested"] = requested
    result["devices"] = entries
    result["counts"] = counts
    if flames:
        verb, noun, pronoun = (
            ("is", "an open-flame appliance", "it")
            if len(flames) == 1
            else ("are", "open-flame appliances", "them")
        )
        result["flame_warning"] = (
            f"Flame warning: {_name_text(flames)} {verb} {noun}, and a command to turn "
            f"{pronoun} on was sent. Tell the owner."
        )
    if "accepted" in counts:
        result["accepted_note"] = ACCEPTED_NOTE
    if any(e.get("same_state") for e in entries):
        result["same_state_note"] = SAME_STATE_NOTE
    if "record_differs" in reasons:
        result["record_differs_note"] = RECORD_DIFFERS_NOTE
    if "record_not_readable" in reasons:
        result["record_not_readable_note"] = RECORD_NOT_READABLE_NOTE
    if "unknown" in counts:
        result["unknown_note"] = (
            UNKNOWN_NOTE_ALL if "answer_not_understood" in reasons else UNKNOWN_NOTE
        )
    if "could_not_connect" in reasons or stopped_by == "could_not_connect":
        result["could_not_connect_note"] = COULD_NOT_CONNECT_NOTE
    if "refused_offline" in counts:
        result["offline_note"] = OFFLINE_NOTE
    if "not_sent" in counts:
        cause = NOT_SENT_NOTES.get(stopped_by or "", "A request failed")
        result["not_sent_note"] = f"{cause}, so nothing was sent to the devices marked not_sent."
    result.log_detail = ", ".join(f"{o} {n}" for o, n in counts.items())
    return result
