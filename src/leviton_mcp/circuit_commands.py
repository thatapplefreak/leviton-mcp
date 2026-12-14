"""What the circuit tools do, in brand-neutral terms: argument checks, the shared cap and
command lock, finding the one circuit, whether a request can be sent, the switch-off
warning and the shape of every result.

A circuit command reads the panels fresh, matches the name exactly with case ignored,
and decides from the circuit's state whether the one confirmed request can be sent.
Nothing is refused because of what a circuit may feed. The brand sends the request once,
never resends it, and watches the circuit's record for the panel's report; the result
says whether the panel itself reported the requested state. Once the request has been
handed to the network the tool returns a result, never an error.
"""

from __future__ import annotations

import asyncio
from typing import Literal

from leviton_mcp import errors
from leviton_mcp.brand import Brand, Circuit, CircuitReport, Direction, Panel, Panels
from leviton_mcp.circuit_states import CIRCUIT_STATE_NOTE, not_sent_reason, state_record
from leviton_mcp.command_cap import CommandCap
from leviton_mcp.commands import CommandResult
from leviton_mcp.errors import HomeError
from leviton_mcp.tools import folded, listing

CircuitCommandName = Literal["switch_off_circuit", "switch_on_circuit"]

DIRECTION_WORDS: dict[Direction, str] = {"off": "remotely off", "on": "on"}

# The notes, by outcome and reason. {direction} is "remotely off" or "on"; {watch} is the
# configured watch time in seconds.
NOTES: dict[tuple[str, str | None], str] = {
    ("reported", None): (
        "reported means the cloud accepted the request and the panel then reported the "
        "circuit {direction} (see after). That is the panel's own report, not only the "
        "cloud's record of the request. Do not resend on your own."
    ),
    ("accepted", "not_reported"): (
        "The cloud accepted the request, but the panel had not reported the circuit "
        "{direction} when the server stopped watching, {watch} seconds later (see after). "
        "Whether the panel will act is not known. Do not resend on your own: tell the owner, "
        "and check the circuit with list_panels in a minute."
    ),
    ("accepted", "reported_other"): (
        "The cloud accepted the request, but the panel then reported a state other than the "
        "one requested (see after). Tell the owner: the circuit may need to be checked at "
        "the panel or in the brand's app. Do not resend on your own."
    ),
    ("accepted", "watch_failed"): (
        "The cloud accepted the request, but the server could not read the circuit's state "
        "afterwards, so whether the panel acted is not known. Read it with list_panels before "
        "doing anything else, and tell the owner. Do not resend on your own."
    ),
    ("not_sent", "panel_offline"): (
        "The cloud shows this circuit's panel offline, so nothing was sent. Switching a "
        "circuit while its panel is offline has not been tested."
    ),
    ("not_sent", "locked"): (
        "The cloud marks this circuit as locked. What that means has not been checked, so "
        "this server does not switch it, and nothing was sent. The owner can use the brand's "
        "app."
    ),
    ("not_sent", "not_reporting"): (
        "The panel reports that it is not in contact with this circuit, so its state is not "
        "known and nothing was sent."
    ),
    ("not_sent", "state_unknown"): (
        "This circuit's state is one this server does not understand, so nothing was sent. "
        "The owner can check it in the brand's app."
    ),
    ("not_sent", "remote_switch_busy"): (
        "The panel reports this circuit's remote switch as still changing (see before), so "
        "nothing was sent. Check it again with list_panels in a minute."
    ),
    ("not_sent", "remote_switch_fault"): (
        "The panel reports a problem with this circuit's remote switch (see before), so "
        "nothing was sent. The owner should check the circuit at the panel or in the brand's "
        "app."
    ),
    ("not_sent", "remote_state_unknown"): (
        "The panel does not report whether this circuit is remotely on or off, so nothing was sent."
    ),
    ("not_sent", "already_off"): (
        "The panel already reports this circuit remotely off, so nothing was sent. Its handle "
        "still shows on: it must not be treated as safe to work on."
    ),
    ("not_sent", "already_on"): "The panel already reports this circuit on, so nothing was sent.",
    ("not_sent", "sign_in_failed"): (
        "The server could not sign in to send the request, so nothing was sent."
    ),
    ("not_sent", "could_not_connect"): (
        "The server could not connect to the cloud, so the request was not sent and changed "
        "nothing. The home's or the server's internet connection may be down: tell the owner."
    ),
    ("not_sent", "not_sendable"): (
        "The server could not send the request (see the server log), so nothing was sent."
    ),
}
REPORTED_WITH_REASON_NOTE = (
    "The cloud did not answer the request properly (see reason), but the panel then reported "
    "the circuit {direction} (see after). Do not resend on your own."
)
UNKNOWN_NOTE = (
    "A request was sent, but the cloud did not answer it (no_answer_from_cloud), answered "
    "with an error of its own (cloud_error) or gave an answer this server does not "
    "understand (answer_not_understood), and the panel had not reported the circuit "
    "{direction} when the server stopped watching (see after, if present). Whether it was "
    "applied is not known. Read the circuit with list_panels before sending anything else, "
    "and tell the owner. Do not resend on your own."
)
FAILED_NOTE = (
    "The cloud refused the request (see reason and http_status). Tell the owner. Do not "
    "resend on your own."
)
# Two reasons whose note depends on the direction.
PANEL_NOTES: dict[tuple[str, Direction], str] = {
    ("tripped", "on"): (
        "This circuit has tripped (see before). It cannot be switched on remotely: it has to "
        "be reset at the panel, by a person, after the cause has been dealt with. Nothing was "
        "sent."
    ),
    ("tripped", "off"): (
        "This circuit has tripped (see before), so it is already off, and nothing was sent. "
        "It has to be reset at the panel."
    ),
    ("off_at_panel", "on"): (
        "This circuit is off at its handle in the panel. It cannot be switched on remotely: "
        "someone has to switch it on at the panel. Nothing was sent."
    ),
    ("off_at_panel", "off"): (
        "This circuit is already off at its handle in the panel, so nothing was sent."
    ),
}
REPORTED_WARNING = (
    "Switch-off warning: the panel reports that it switched off the circuit {name} ({panel}), "
    "so power to everything on that circuit was cut. Its handle at the panel still shows on: "
    "a circuit switched off this way must not be treated as safe to work on. Tell the owner."
)
SENT_WARNING = (
    "Switch-off warning: a request to switch off the circuit {name} ({panel}) was sent, so "
    "power to everything on that circuit may have been cut. A circuit switched off this way "
    "still shows on at its handle in the panel and must not be treated as safe to work on. "
    "Tell the owner."
)
UNTESTED_NOTE = (
    "Switching circuits was tested live once, on one two-pole circuit that was drawing "
    "nothing. This circuit differs (see untested), so the panel's behaviour in this case has "
    "not been observed. The outcome still says only what the panel reported."
)


class CircuitCommands:
    """The two circuit tools, over one brand. They share the command lock and the cap
    with the device commands, so one command of either sort runs at a time."""

    def __init__(self, brand: Brand, lock: asyncio.Lock, cap: CommandCap) -> None:
        self._brand = brand
        self._lock = lock
        self._cap = cap

    async def switch_off_circuit(self, circuit: str, panel: str | None) -> CommandResult:
        return await self._run("switch_off_circuit", "off", circuit, panel)

    async def switch_on_circuit(self, circuit: str, panel: str | None) -> CommandResult:
        return await self._run("switch_on_circuit", "on", circuit, panel)

    async def _run(
        self,
        command: CircuitCommandName,
        direction: Direction,
        circuit: str,
        panel: str | None,
    ) -> CommandResult:
        if not isinstance(circuit, str) or not circuit.strip():
            raise HomeError(
                errors.INVALID_ARGUMENT, "Name one circuit, by its name from list_panels."
            )
        if panel is not None and not panel.strip():
            raise HomeError(errors.INVALID_ARGUMENT, "The panel name is empty.")
        async with self._lock:
            self._cap.check()
            panels = await self._brand.read_panels()
            if not panels.panels:
                raise HomeError(errors.NO_DATA, "The home has no panel.")
            found_panel, found = _resolve(panels, panel, circuit)
            if not found.metered:
                raise HomeError(
                    errors.NOT_METERED,
                    f"Circuit {found.name!r} is not metered, so it cannot be switched remotely.",
                )
            if not found.remote_capable:
                raise HomeError(
                    errors.UNSUPPORTED,
                    f"Circuit {found.name!r} is metered, but the panel does not offer "
                    "switching it remotely.",
                )
            reason = not_sent_reason(found_panel, found, direction)
            if reason is not None:
                report = CircuitReport("not_sent", reason)
            else:
                # The cap counts the command only once the request is about to go out.
                report = await self._brand.switch_circuit(
                    found_panel, found, direction, self._cap.record
                )
        return _result(command, direction, found_panel, found, report)


def _resolve(panels: Panels, panel: str | None, circuit: str) -> tuple[Panel, Circuit]:
    """The one circuit named, matched exactly with case ignored, over every panel or the
    one named."""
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
    matches = [(p, c) for p in candidates for c in p.circuits if folded(c.name) == folded(circuit)]
    if not matches:
        # Only metered names: only those could be switched, and a long list of unnamed
        # ordinary positions would hide them.
        names = listing(c.name for p in candidates for c in p.circuits if c.metered)
        where, there = (f" in {candidates[0].name}", " there") if panel is not None else ("", "")
        raise HomeError(
            errors.UNKNOWN_CIRCUIT,
            f"No circuit{where} is named {circuit!r}. The metered circuits{there} are: "
            f"{names}. list_panels shows every circuit and which can be switched.",
        )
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


def _note(report: CircuitReport, direction: Direction) -> str:
    words = DIRECTION_WORDS[direction]
    if report.outcome == "reported" and report.reason is not None:
        return REPORTED_WITH_REASON_NOTE.format(direction=words)
    if report.outcome == "unknown":
        return UNKNOWN_NOTE.format(direction=words)
    if report.outcome == "failed":
        return FAILED_NOTE
    if (report.reason or "", direction) in PANEL_NOTES:
        return PANEL_NOTES[(report.reason or "", direction)]
    return NOTES[(report.outcome, report.reason)].format(
        direction=words, watch=f"{report.watch_limit:g}"
    )


def _untested(circuit: Circuit, direction: Direction) -> list[str]:
    """How the circuit differs from the one tested live: two poles, drawing nothing."""
    flags = []
    if circuit.poles == 1:
        flags.append("single_pole")
    elif circuit.poles != 2:
        flags.append("poles_unknown")
    if direction == "off":
        if circuit.watts is None:
            flags.append("no_draw_reading")
        elif circuit.watts > 0:
            flags.append("drawing_power")
    return flags


def _result(
    command: CircuitCommandName,
    direction: Direction,
    panel: Panel,
    circuit: Circuit,
    report: CircuitReport,
) -> CommandResult:
    result = CommandResult(
        command=command,
        circuit={
            "name": circuit.name,
            "panel": panel.name,
            "position": circuit.position,
            "poles": circuit.poles,
        },
        outcome=report.outcome,
    )
    if report.reason is not None:
        result["reason"] = report.reason
    if report.http_status is not None:
        result["http_status"] = report.http_status
    result["before"] = state_record(circuit)
    if report.after is not None:
        result["after"] = state_record(report.after)
    if report.watched_seconds is not None:
        result["watched_seconds"] = report.watched_seconds
    result["note"] = _note(report, direction)
    if report.reached_cloud:
        if direction == "off":
            warning = REPORTED_WARNING if report.outcome == "reported" else SENT_WARNING
            result["switch_off_warning"] = warning.format(name=circuit.name, panel=panel.name)
        untested = _untested(circuit, direction)
        if untested:
            result["untested"] = untested
            result["untested_note"] = UNTESTED_NOTE
    result["state_note"] = CIRCUIT_STATE_NOTE
    result.log_detail = (
        report.outcome if report.reason is None else f"{report.outcome}, {report.reason}"
    )
    return result
