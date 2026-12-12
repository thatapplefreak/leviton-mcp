"""What the `history` and `occupancy` tools do, in brand-neutral terms.

`history` reads the files this machine's recorder wrote and never contacts the cloud: in
a process that is not recording it reads them read-only (never writing, pruning or
repairing them). Every answer says when the server was and was not monitoring in the
period asked about, so that "nothing happened" is never said about a gap.

`occupancy` reads the cloud fresh, like `list_devices`, and adds since when a room has
been occupied or empty only when the history shows it without a gap since.

Results hold names, rooms, kinds, times and words only: never a key.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from leviton_mcp import errors
from leviton_mcp.brand import Brand, Record
from leviton_mcp.config import Settings
from leviton_mcp.errors import HomeError
from leviton_mcp.history_files import (
    DEVICE_RETENTION,
    OCCUPANCY_CHANGES,
    OCCUPANCY_RETENTION,
    STATE_CHANGES,
    History,
    Line,
    Window,
    held_by_another,
    open_window_end,
    read_history,
    read_status,
    status_time,
    windows_of,
)
from leviton_mcp.kind_overrides import load_kind_overrides
from leviton_mcp.recorder import Recorder
from leviton_mcp.times import Clock, from_utc_text, local_text, zone
from leviton_mcp.tools import KIND_FILTERS, folded, listing, record_result

DEFAULT_PERIOD = timedelta(hours=24)
# Another process rewrites its status every 60 s: three missed rewrites and it is not
# taken to be monitoring any more.
STATUS_STALE = timedelta(seconds=180)
MAX_WINDOWS = 100
DEFAULT_LIMIT = 50
MAX_LIMIT = 500

GAPS_NOTE = (
    "The server was not monitoring during the gaps listed, so changes then are missing from "
    "the history. Do not say nothing happened during a gap."
)
# The spec's text named only the HTTP service; the recorder mode records too.
NEVER_NOTE = (
    "Nothing has been recorded on this machine. History is kept only while the HTTP "
    "service or the recorder is running and connected."
)
SOURCE_NOTE = (
    "source this_server: this server asked the cloud for it; elsewhere with via "
    "cloud_client: another app or service asked the cloud for it; in both cases it is what "
    "the cloud recorded, not proof that the device acted. elsewhere with via "
    "no_cloud_client: reported without a cloud client, which is how changes made at the "
    "device look; whether schedules look like this too is not known. unknown: not seen "
    "live, found later."
)
BETWEEN_NOTE = (
    "Changes with between instead of at were found after the fact: the device's state "
    "differed from what was last recorded, so it changed at some time in that interval, "
    "perhaps more than once."
)
OCCUPANCY_NOTE = "Occupancy changes are kept for 7 days only."
RETENTION_NOTE = "The history goes back 90 days; the period was shortened to that."
OCCUPANCY_ONLY_WITH_POWER_NOTE = (
    "Occupancy has so far only been seen reported together with an on or off change; a "
    "room becoming occupied while its light was already on may not be recorded."
)
OCCUPANCY_READ_NOTE = (
    "Occupancy is what the cloud last recorded for each device that reports it. Offline "
    "devices show their last known occupancy. since is given only when the history shows "
    "when it began."
)
NONE_REPORTS_NOTE = "No device in the home reports occupancy."
NONE_IN_ROOM_NOTE = "No device in this room reports occupancy."
# The recorder's silence limit (the brand's default): a connection that sends nothing for
# this long is treated as lost, and its window ends at its last message.
SILENCE_SECONDS = 90
CONFIRMED_NOTE = (
    "The connection is open and the server is monitoring now. The last message from the "
    "cloud arrived at {until}. A change after that would have arrived as a newer message, "
    "so the time since then is counted as monitored, not as a gap. If nothing arrives for "
    "{silence} seconds, the connection is treated as lost and the window ends at its last "
    "message."
)
STALE_NOTE = (
    "The recording process has not updated its status since {since}; it may have stopped "
    "or hung. Monitoring is not assumed after the last time it confirmed."
)
CHANGE_SETS = {
    "all": STATE_CHANGES | OCCUPANCY_CHANGES,
    "state": STATE_CHANGES,
    "occupancy": OCCUPANCY_CHANGES,
}


@dataclass
class _View:
    """The history and what is known about monitoring, as of one moment."""

    now: datetime
    history: History
    windows: list[Window]
    covered_until: list[datetime]  # per window: the end of the time it covers
    recorder: str  # this_process, another_process or none
    monitoring_now: bool
    state: str | None
    devices_not_monitored: int
    zone: ZoneInfo
    problem: str | None = None  # why recording stopped, in general terms
    stale_since: datetime | None = None  # the recording process's last status update
    confirmed_until: datetime | None = None  # while monitoring now: the last message

    @property
    def open_window(self) -> Window | None:
        if self.monitoring_now and self.windows and self.windows[-1].end is None:
            return self.windows[-1]
        return None


def _required_name(value: str | None, what: str) -> str | None:
    if value is not None and not value.strip():
        raise HomeError(errors.INVALID_ARGUMENT, f"The {what} name is empty.")
    return value


class HistoryTools:
    def __init__(
        self, brand: Brand, settings: Settings, clock: Clock, recorder: Recorder | None
    ) -> None:
        self._brand = brand
        self._settings = settings
        self._clock = clock
        self._recorder = recorder

    def _view(self) -> _View:
        now = self._clock()
        settings = self._settings
        history = read_history(settings.history_path, now)
        status = read_status(settings.monitoring_status_path)
        windows = windows_of(history.lines)
        recorder = self._recorder
        problem = recorder.problem if recorder is not None else None
        stale_since = None
        if recorder is not None and recorder.holds_lock:
            who = "this_process"
            monitoring_now = recorder.monitoring_now
            state = recorder.state
            not_monitored = recorder.devices_not_monitored
            confirmed = recorder.confirmed_until
        else:
            who = "another_process" if held_by_another(settings.recorder_lock_path) else "none"
            updated = status_time(status, "updated")
            fresh = updated is not None and now - updated <= STATUS_STALE
            if who == "another_process" and not fresh:
                stale_since = updated
            monitoring_now = (
                who == "another_process"
                and fresh
                and status is not None
                and status.get("state") == "monitoring"
                and bool(windows)
                and windows[-1].end is None
                and status_time(status, "window_started") == windows[-1].start
            )
            other = status if who == "another_process" else None
            confirmed = status_time(status, "confirmed_until") if monitoring_now else None
            state = other.get("state") if other else "stopped"
            raw = other.get("devices_not_monitored") if other else None
            not_monitored = raw if type(raw) is int else 0
            if other and isinstance(other.get("problem"), str):
                problem = other["problem"]
        covered = []
        confirmed_now = None
        for index, window in enumerate(windows):
            if window.end is not None:
                covered.append(window.end)
                continue
            # Open in the file: covered only as far as proven.
            last = index == len(windows) - 1
            if last and monitoring_now:
                # Connected and confirmed now: a change after the last message would have
                # arrived as a newer one, so the time since is not a gap. It is reported
                # apart, as confirmed_until.
                end = now
                confirmed_now = max(confirmed or window.start, window.start)
            else:
                end = open_window_end(window, history.lines, status)
            covered.append(end)
            if not (last and who != "none"):
                window.end, window.reason = end, "stopped_unexpectedly"
        time_zone = windows[-1].time_zone if windows else None
        if time_zone is None and recorder is not None:
            time_zone = recorder.time_zone
        return _View(
            now,
            history,
            windows,
            covered,
            who,
            monitoring_now,
            None if monitoring_now else state,
            not_monitored,
            zone(time_zone),
            problem,
            stale_since,
            confirmed_now,
        )

    # --- history ---------------------------------------------------------------------

    async def history(
        self,
        device: str | None,
        room: str | None,
        kind: str | None,
        changes: str,
        since: str | None,
        until: str | None,
        limit: Any,
    ) -> dict[str, Any]:
        device, room = _required_name(device, "device"), _required_name(room, "room")
        if device is not None and kind is not None:
            raise HomeError(
                errors.INVALID_ARGUMENT,
                "Give a device or a kind, not both (a room may go with either).",
            )
        if changes not in CHANGE_SETS:
            raise HomeError(errors.INVALID_ARGUMENT, "changes must be all, state or occupancy.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
            raise HomeError(
                errors.INVALID_ARGUMENT, f"limit must be a whole number from 1 to {MAX_LIMIT}."
            )
        overrides = load_kind_overrides(self._settings.kind_overrides_path)
        view = await asyncio.to_thread(self._view)
        now, local = view.now, view.zone
        end = _parse_time(until, "until", local) if until is not None else now
        start = _parse_time(since, "since", local) if since is not None else end - DEFAULT_PERIOD
        if start > end:
            raise HomeError(errors.INVALID_ARGUMENT, "since is after until.")
        moved = False
        if start < now - DEVICE_RETENTION:
            start, moved = now - DEVICE_RETENTION, True
            if start > end:
                end = start
        recorded = view.history.exists and bool(view.windows)
        lines = [line for line in view.history.lines if line.type == "change"]
        keys = _matching_keys(view, lines, device, room) if recorded else None
        wanted = CHANGE_SETS[changes]
        shown = []
        for line in reversed(lines):  # newest first; the later of two at one time first
            item = line.item
            if item["change"] not in wanted or not _in_period(line, start, end):
                continue
            if keys is not None and item["device"]["key"] not in keys:
                continue
            if room is not None and keys is None and folded(item["device"]["room"]) != folded(room):
                continue
            override = overrides.get(folded(item["device"]["name"]))
            effective = override.kind if override else item["device"]["kind"]
            if kind is not None and effective not in KIND_FILTERS[kind]:
                continue
            shown.append(_change_result(item, effective, local))
        result: dict[str, Any] = {
            "changes": shown[:limit],
            "count": min(len(shown), limit),
            "truncated": len(shown) > limit,
            "period": {"since": local_text(start, local), "until": local_text(end, local)},
            "monitoring": _monitoring(view, start, min(end, now)),
            "retention": {
                "device_changes_days": DEVICE_RETENTION.days,
                "occupancy_days": OCCUPANCY_RETENTION.days,
            },
        }
        if view.history.unreadable:
            result["unreadable_lines"] = view.history.unreadable
        _notes(result, recorded, changes, start, now, moved)
        return result

    # --- occupancy -------------------------------------------------------------------

    async def occupancy(self, room: str | None) -> dict[str, Any]:
        room = _required_name(room, "room")
        home = await self._brand.read_home()
        if room is not None and folded(room) not in {folded(r) for r in home.rooms}:
            raise HomeError(
                errors.UNKNOWN_ROOM,
                f"No room is named {room!r}. The rooms are: {listing(home.rooms)}.",
            )
        reporting = sorted(
            (
                d
                for d in home.devices
                if d.occupied is not None and (room is None or folded(d.room) == folded(room))
            ),
            key=lambda d: (d.room.casefold(), d.name.casefold()),
        )
        local = zone(home.time_zone)
        since = await self._occupancy_since() if reporting else {}
        devices = []
        for device in reporting:
            entry: dict[str, Any] = {
                "device": device.name,
                "room": device.room,
                "occupancy": "occupied" if device.occupied else "empty",
                "online": device.online,
            }
            latest = since.get(device.key)
            if latest is not None and latest[0] == device.occupied:
                entry["since"] = local_text(latest[1], local)
            devices.append(entry)
        result: dict[str, Any] = {"devices": devices, "count": len(devices)}
        if devices:
            result["note"] = OCCUPANCY_READ_NOTE
        else:
            result["none_note"] = NONE_IN_ROOM_NOTE if room is not None else NONE_REPORTS_NOTE
        return result

    async def _occupancy_since(self) -> dict[str, tuple[bool, datetime]]:
        """Per device key, its latest occupancy change in the window open now, when the
        server is monitoring now; nothing otherwise (a gap could hide a later change)."""
        try:
            view = await asyncio.to_thread(self._view)
        except HomeError:
            return {}
        window = view.open_window
        if window is None:
            return {}
        latest: dict[str, tuple[bool, datetime]] = {}
        for line in view.history.lines:
            item = line.item
            if line.type == "change" and item["change"] in OCCUPANCY_CHANGES:
                if item["found"] == "live" and line.at >= window.start:
                    latest[item["device"]["key"]] = (item["change"] == "occupied", line.at)
        return latest


# --- the parts of a history answer ------------------------------------------------------


def _parse_time(text: str, what: str, local: ZoneInfo) -> datetime:
    try:
        moment = datetime.fromisoformat(text.strip())
    except ValueError:
        raise HomeError(
            errors.INVALID_ARGUMENT,
            f"{what} must be an ISO 8601 date-time, such as 2026-03-10T08:00.",
        ) from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=local)
    return moment


def _in_period(line: Line, start: datetime, end: datetime) -> bool:
    between = line.item.get("between")
    if line.item["found"] != "live" and isinstance(between, dict):
        begin = from_utc_text(between.get("from")) or line.at
        return begin <= end and line.at >= start
    return start <= line.at <= end


def _matching_keys(
    view: _View, lines: list[Line], device: str | None, room: str | None
) -> set[str] | None:
    """The keys of the devices named, checked against the names in the history: its
    retained changes and its latest baseline. None when no device is named."""
    entries = [
        (line.item["device"]["key"], line.item["device"]["name"], line.item["device"]["room"])
        for line in lines
    ]
    if view.windows:
        entries += [
            (entry["key"], entry["name"], entry["room"]) for entry in view.windows[-1].baseline
        ]
    if room is not None and folded(room) not in {folded(r) for _, _, r in entries}:
        raise HomeError(
            errors.UNKNOWN_ROOM,
            f"No room in the history is named {room!r}. The rooms are: "
            f"{listing(r for _, _, r in entries)}.",
        )
    if device is None:
        return None
    named = [(k, n, r) for k, n, r in entries if folded(n) == folded(device)]
    if room is not None:
        named = [(k, n, r) for k, n, r in named if folded(r) == folded(room)]
    if not named:
        where = f" in {room}" if room is not None else ""
        in_room = [n for _, n, r in entries if room is None or folded(r) == folded(room)]
        raise HomeError(
            errors.UNKNOWN_DEVICE,
            f"No device{where} in the history is named {device!r}. The devices are: "
            f"{listing(in_room)}.",
        )
    rooms = list(dict.fromkeys(r for _, _, r in named))
    if room is None and len({k for k, _, _ in named}) > 1 and len(rooms) > 1:
        raise HomeError(
            errors.AMBIGUOUS_NAME,
            f"More than one device is named {device!r}, in: {', '.join(rooms)}. Name the room too.",
        )
    return {k for k, _, _ in named}


def _record_result(record: dict[str, Any] | None) -> dict[str, Any] | None:
    if record is None:
        return None
    speed = record.get("speed")
    shaped = record_result(
        Record(
            bool(record.get("on")),
            record.get("brightness") if type(record.get("brightness")) is int else None,
            speed if speed in ("low", "medium", "high", "max") else None,
            record.get("speed_exact") is not False,
        )
    )
    if isinstance(record.get("occupied"), bool):
        shaped["occupancy"] = "occupied" if record["occupied"] else "empty"
    return shaped


def _change_result(item: dict[str, Any], kind: str, local: ZoneInfo) -> dict[str, Any]:
    live = item["found"] == "live"
    at = from_utc_text(item["t"])
    result: dict[str, Any] = {"at": local_text(at, local) if live and at else None}
    if not live:
        between = item["between"]
        result["between"] = {
            "from": local_text(from_utc_text(between["from"]) or at, local),  # type: ignore[arg-type]
            "to": local_text(from_utc_text(between["to"]) or at, local),  # type: ignore[arg-type]
        }
    result |= {
        "device": item["device"]["name"],
        "room": item["device"]["room"],
        "kind": kind,
        "change": item["change"],
    }
    if type(item.get("brightness")) is int:
        result["brightness"] = item["brightness"]
    if item.get("speed") in ("low", "medium", "high", "max"):
        result["speed"] = item["speed"]
        if item.get("speed_exact") is False:
            shaped = record_result(Record(True, speed=item["speed"], speed_exact=False))
            result["speed_note"] = shaped["speed_note"]
    result["previous"] = _record_result(item.get("previous"))
    result["source"] = item["source"]
    if isinstance(item.get("via"), str):
        result["via"] = item["via"]
    if not live:
        result["found"] = item["found"]
    return result


def _monitoring(view: _View, start: datetime, end: datetime) -> dict[str, Any]:
    local = view.zone
    overlapping = [
        (window, covered)
        for window, covered in zip(view.windows, view.covered_until, strict=True)
        if window.start <= end and covered >= start
    ]
    shown = overlapping[-MAX_WINDOWS:]
    gaps = []
    cursor = start
    for window, covered in overlapping:
        if window.start > cursor:
            gaps.append((cursor, min(window.start, end)))
        cursor = max(cursor, covered)
    if cursor < end:
        gaps.append((cursor, end))
    gaps = [(a, b) for a, b in gaps if b > a]
    if not gaps:
        monitored = "all"
    elif len(gaps) == 1 and gaps[0] == (start, end):
        monitored = "none"
    else:
        monitored = "part"
    result: dict[str, Any] = {
        "monitored": monitored,
        "windows": [
            {
                "start": local_text(window.start, local),
                "end": None if window.end is None else local_text(window.end, local),
                "end_reason": window.reason,
            }
            for window, _ in shown
        ],
    }
    if len(overlapping) > MAX_WINDOWS:
        result["windows_truncated"] = True
    result["gaps"] = [{"from": local_text(a, local), "to": local_text(b, local)} for a, b in gaps]
    result["monitoring_now"] = view.monitoring_now
    if view.confirmed_until is not None:
        result["confirmed_until"] = local_text(view.confirmed_until, local)
        result["confirmed_note"] = CONFIRMED_NOTE.format(
            until=result["confirmed_until"], silence=SILENCE_SECONDS
        )
    result["recorder"] = view.recorder
    if not view.monitoring_now and view.state is not None:
        result["state"] = view.state
    if view.devices_not_monitored:
        result["devices_not_monitored"] = view.devices_not_monitored
    if view.problem is not None:
        result["problem"] = view.problem
    if view.stale_since is not None:
        result["status_note"] = STALE_NOTE.format(since=local_text(view.stale_since, local))
    return result


def _notes(
    result: dict[str, Any],
    recorded: bool,
    changes: str,
    start: datetime,
    now: datetime,
    moved: bool,
) -> None:
    if result["monitoring"]["gaps"]:
        result["gaps_note"] = GAPS_NOTE
    if not recorded:
        result["never_note"] = NEVER_NOTE
    shown = result["changes"]
    if shown:
        result["source_note"] = SOURCE_NOTE
    if any(change["at"] is None for change in shown):
        result["between_note"] = BETWEEN_NOTE
    occupancy = changes in ("all", "occupancy")
    if occupancy and start < now - OCCUPANCY_RETENTION:
        result["occupancy_note"] = OCCUPANCY_NOTE
    if moved:
        result["retention_note"] = RETENTION_NOTE
    if occupancy:
        result["occupancy_only_with_power_note"] = OCCUPANCY_ONLY_WITH_POWER_NOTE
