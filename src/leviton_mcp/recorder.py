"""The recorder: keeps the live connection open and records the history.

Only one process records: the HTTP service, or the ``record`` mode, whichever holds the
recorder lock. A stdio process never builds a recorder, so it can never open a
websocket.

One connection attempt reads the home, opens the brand's live feed (sign-in, "ready",
a subscription per device), then reads the home again as the baseline: the monitoring
window starts when that read completes. From then on every message that shows a device's
state became different is recorded as a change. Every hour the home is read again: new
devices are subscribed, and a device whose recorded state differs from the read (with no
message for 5 minutes) means the connection missed something: that change is recorded as
found in a read and the connection is renewed.

A window always ends at the arrival time of the last message received on its connection,
never at the time the problem was noticed. Reconnects back off 5 s, 30 s, 2 min, 5 min,
then 15 min, and go back to the first step only after a connection has stayed ready for
10 minutes. No two attempts start within 5 s of each other.

Log lines carry counts, reason words and delays only: never a name, key, value or
message.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from leviton_mcp import errors
from leviton_mcp.brand import (
    Alive,
    Brand,
    Device,
    EndReason,
    Home,
    LiveFeed,
    LiveFeedEnded,
    LiveFeedRefused,
    LiveFeedUnavailable,
    Observation,
    Speed,
)
from leviton_mcp.config import Settings
from leviton_mcp.errors import HomeError
from leviton_mcp.history_files import (
    STATE_CHANGES,
    HistoryWriter,
    Line,
    RecorderLock,
    SharedFile,
    read_status,
    status_time,
    windows_of,
    write_status,
)
from leviton_mcp.times import Clock, utc_text

_LOGGER = logging.getLogger(__name__)

Sleep = Callable[[float], Awaitable[None]]

BACKOFF = (5.0, 30.0, 120.0, 300.0, 900.0)  # seconds; the last repeats
RESET_AFTER = timedelta(minutes=10)  # ready this long: the backoff starts over
FLOOR = timedelta(seconds=5)  # never two attempts closer than this
PLANNED_EVERY = timedelta(minutes=10)  # at most one reconnect for a renewed token
QUIET = timedelta(minutes=5)  # a device with a message this recent is not reconciled
SIGN_IN_STOPPED = frozenset(
    {errors.AUTH_FAILURE, errors.TWO_FACTOR_REQUIRED, errors.ACCOUNT_LOCKED, errors.RATE_LIMITED}
)


@dataclass(frozen=True)
class RecorderTimings:
    """Limits and intervals, in seconds. Fixed in code; tests shorten them."""

    read: float = 60.0  # one home read
    refresh: float = 3600.0  # the home is read again, and reconciled
    status: float = 60.0  # the status file is rewritten while a window is open
    prune: float = 3600.0
    lock_retry: float = 60.0  # another process records: try the lock again
    history_retry: float = 60.0  # the history cannot be written: try again
    stop: float = 5.0  # shutdown, at most


@dataclass
class _Tracked:
    """One device as the recorder knows it in this window."""

    name: str
    room: str
    kind: str
    control: str
    on: bool | None
    brightness: int | None = None
    speed: Speed | None = None
    speed_exact: bool = True
    occupied: bool | None = None
    last_message: datetime | None = None

    @classmethod
    def of(cls, device: Device) -> _Tracked:
        tracked = cls(device.name, device.room, device.kind, device.control, device.on)
        tracked.adopt(device)
        tracked.occupied = device.occupied
        return tracked

    def adopt(self, device: Device) -> None:
        """Take the device's name, room, kind and recorded state from a read."""
        self.name, self.room, self.kind, self.control = (
            device.name,
            device.room,
            device.kind,
            device.control,
        )
        self.on = device.on
        if device.control == "dimmer":
            self.brightness = device.brightness
        elif device.control == "fan_speeds":
            self.speed, self.speed_exact = device.speed, device.speed_exact

    def record(self, *, occupancy: bool = True) -> dict[str, Any] | None:
        if self.on is None:
            return None
        record: dict[str, Any] = {"on": self.on}
        if self.brightness is not None and self.control == "dimmer":
            record["brightness"] = self.brightness
        if self.speed is not None and self.control == "fan_speeds":
            record["speed"] = self.speed
            record["speed_exact"] = self.speed_exact
        if occupancy and self.occupied is not None:
            record["occupied"] = self.occupied
        return record

    def level(self) -> dict[str, Any]:
        """The current brightness or speed, for a change that carries it."""
        if self.control == "dimmer" and self.brightness is not None:
            return {"brightness": self.brightness}
        if self.control == "fan_speeds" and self.speed is not None:
            return {"speed": self.speed, "speed_exact": self.speed_exact}
        return {}


def _baseline_record(device: Device) -> dict[str, Any]:
    tracked = _Tracked.of(device)
    return tracked.record(occupancy=False) or {"on": device.on}


@dataclass
class _Window:
    start: datetime
    last_alive: datetime  # the last proof of life; the window ends here
    last_written: datetime
    tracked: dict[str, _Tracked] = field(default_factory=dict)

    @property
    def end(self) -> datetime:
        return max(self.last_alive, self.start)


@dataclass(frozen=True)
class _Ended:
    reason: EndReason
    ready_for: timedelta


class _Failed(Exception):  # noqa: N818
    def __init__(self, why: str, sign_in_stopped: bool = False) -> None:
        super().__init__(why)
        self.why = why
        self.sign_in_stopped = sign_in_stopped


class _NotWritable(Exception):  # noqa: N818
    pass


_SOURCES = {
    "this_server": ("this_server", "cloud_client"),
    "cloud_client": ("elsewhere", "cloud_client"),
    "no_cloud_client": ("elsewhere", "no_cloud_client"),
}


def _seconds(delay: float) -> str:
    if delay >= 60 and delay % 60 == 0:
        return f"{int(delay // 60)} min"
    return f"{delay:g} s"


class Recorder:
    """Records the history while it runs. ``run`` until cancelled."""

    def __init__(
        self,
        brand: Brand,
        settings: Settings,
        clock: Clock,
        *,
        sleep: Sleep = asyncio.sleep,
        timings: RecorderTimings | None = None,
    ) -> None:
        self._brand = brand
        self._settings = settings
        self._clock = clock
        self._sleep = sleep
        self._timings = timings or RecorderTimings()
        self._writer = HistoryWriter(settings.history_path)
        self._lock = RecorderLock(settings.recorder_lock_path)
        self._window: _Window | None = None
        self._pending_end: dict[str, Any] | None = None  # a window end not yet written
        self._state = "connecting"
        self._next_attempt: datetime | None = None
        self._status_failed = False
        self.time_zone: str | None = None
        self.devices_not_monitored = 0

    # --- what the tools ask ----------------------------------------------------------

    @property
    def holds_lock(self) -> bool:
        return self._lock.held

    @property
    def monitoring_now(self) -> bool:
        return self._window is not None

    @property
    def state(self) -> str:
        return "monitoring" if self._window is not None else self._state

    # --- running ---------------------------------------------------------------------

    async def run(self) -> None:
        prune: asyncio.Task[None] | None = None
        try:
            await self._take_lock()
            await self._start_up()
            prune = asyncio.create_task(self._prune_every_hour(), name="history-prune")
            await self._connect_forever()
        finally:
            if prune is not None:
                prune.cancel()
                with contextlib.suppress(BaseException):
                    await prune
            if self._lock.held:
                self._state, self._next_attempt = "stopped", None
                self._write_status()
            self._lock.release()

    async def _take_lock(self) -> None:
        told = False
        while True:
            try:
                if self._lock.acquire():
                    _LOGGER.info("This process records the history")
                    return
                if not told:
                    _LOGGER.warning("Another process is recording the history; this one will not")
                    told = True
            except SharedFile as shared:
                _LOGGER.error("%s %s is readable by others; not recording", shared.what,
                              shared.path.name)  # fmt: skip
            except OSError as exc:
                _LOGGER.error("The recorder lock could not be taken (%s)", type(exc).__name__)
            await asyncio.sleep(self._timings.lock_retry)

    async def _start_up(self) -> None:
        """Close a window a crash left open, then prune. Retried while a file is shared
        or cannot be read."""
        while True:
            try:
                await asyncio.to_thread(self._recover)
                await asyncio.to_thread(self._writer.prune, self._clock())
                return
            except SharedFile as shared:
                _LOGGER.error("%s %s is readable by others; not recording", shared.what,
                              shared.path.name)  # fmt: skip
            except HomeError as exc:
                _LOGGER.error("Not recording: %s", exc.message)
            except OSError as exc:
                _LOGGER.error("The history could not be read (%s); not recording",
                              type(exc).__name__)  # fmt: skip
            self._state = "history_not_writable"
            await asyncio.sleep(self._timings.history_retry)

    def _recover(self) -> None:
        lines, bad = self._writer.read_all()
        if bad:
            _LOGGER.info("Skipped %d history lines that could not be read", bad)
        starts = [line for line in lines if line.type in ("window_started", "window_ended")]
        if not starts or starts[-1].type != "window_started":
            return
        start = starts[-1].at
        status = read_status(self._settings.monitoring_status_path)
        end = None
        if status_time(status, "window_started") == start:
            end = status_time(status, "confirmed_until")
        if end is None:
            changes = [line.at for line in lines if line.type == "change" and line.at >= start]
            end = max(changes, default=start)
        self._writer.append([_end_line(max(end, start), start, "stopped_unexpectedly")])
        _LOGGER.info("Monitoring window ended (stopped_unexpectedly) at the last confirmed time")

    async def _prune_every_hour(self) -> None:
        while True:
            await asyncio.sleep(self._timings.prune)
            try:
                await asyncio.to_thread(self._writer.prune, self._clock())
            except Exception as exc:
                _LOGGER.warning("The history could not be pruned (%s)", type(exc).__name__)

    async def _connect_forever(self) -> None:
        step = 0
        last_attempt: datetime | None = None
        last_planned: datetime | None = None
        while True:
            if last_attempt is not None:
                since = self._clock() - last_attempt
                if since < FLOOR:
                    await self._sleep((FLOOR - since).total_seconds())
            last_attempt = self._clock()
            self._set_state("connecting")
            try:
                ended = await self._attempt()
            except Exception as exc:
                if not isinstance(exc, _Failed):
                    _LOGGER.error("The live connection failed unexpectedly (%s)",
                                  type(exc).__name__)  # fmt: skip
                failure = exc if isinstance(exc, _Failed) else _Failed("unexpected")
                delay = BACKOFF[min(step, len(BACKOFF) - 1)]
                step += 1
                state = "sign_in_stopped" if failure.sign_in_stopped else "waiting_to_reconnect"
                _LOGGER.info("The live connection could not be made (%s); trying again in %s",
                             failure.why, _seconds(delay))  # fmt: skip
                await self._wait(delay, state)
                continue
            if ended.ready_for >= RESET_AFTER:
                step = 0
            if ended.reason == "history_not_writable":
                await self._until_writable()
                continue
            now = self._clock()
            if ended.reason == "token_renewed" and (
                last_planned is None or now - last_planned >= PLANNED_EVERY
            ):
                last_planned = now
                _LOGGER.info("Monitoring window ended (token_renewed); reconnecting now")
                continue
            delay = BACKOFF[min(step, len(BACKOFF) - 1)]
            step += 1
            _LOGGER.info("Monitoring window ended (%s); reconnecting in %s", ended.reason,
                         _seconds(delay))  # fmt: skip
            await self._wait(delay, "waiting_to_reconnect")

    async def _wait(self, delay: float, state: str) -> None:
        self._set_state(state, self._clock() + timedelta(seconds=delay))
        await self._sleep(delay)

    async def _read_home(self) -> Home:
        try:
            async with asyncio.timeout(self._timings.read):
                return await self._brand.read_home()
        except HomeError as exc:
            raise _Failed(exc.code, exc.code in SIGN_IN_STOPPED) from None
        except TimeoutError:
            raise _Failed(errors.TIMEOUT) from None

    async def _attempt(self) -> _Ended:
        home = await self._read_home()
        try:
            feed = await self._brand.open_live_feed(home.devices)
        except LiveFeedRefused:
            raise _Failed("refused") from None
        except LiveFeedUnavailable:
            raise _Failed("unavailable") from None
        except HomeError as exc:
            raise _Failed(exc.code, exc.code in SIGN_IN_STOPPED) from None
        ready_at = self._clock()
        reason: EndReason = "server_stopped"
        try:
            baseline = await self._read_home()
            if not feed.open:
                raise _Failed("connection_lost")
            self.devices_not_monitored = feed.devices_not_monitored
            try:
                await self._start_window(baseline)
            except _NotWritable:
                return _Ended("history_not_writable", self._clock() - ready_at)
            reason = await self._monitor(feed)
            return _Ended(reason, self._clock() - ready_at)
        except Exception:
            reason = "connection_lost"  # an unexpected failure: the window ends here
            raise
        finally:
            await feed.close()
            if self._window is not None:  # cancelled: the server is stopping
                self._end_window(reason)

    # --- a window --------------------------------------------------------------------

    async def _start_window(self, home: Home) -> None:
        start = self._clock()
        self.time_zone = home.time_zone
        try:
            lines, _ = await asyncio.to_thread(self._writer.read_all)
        except OSError as exc:  # SharedFile included
            self._not_writable(exc)
            raise _NotWritable from None
        known, previous_end = _last_known(lines)
        window = _Window(start, start, start)
        window.tracked = {d.key: _Tracked.of(d) for d in home.devices}
        items: list[dict[str, Any]] = [
            {
                "t": utc_text(start),
                "type": "window_started",
                "time_zone": home.time_zone,
                "baseline": [
                    {
                        "key": d.key,
                        "name": d.name,
                        "room": d.room,
                        "kind": d.kind,
                        "control": d.control,
                        "record": _baseline_record(d),
                    }
                    for d in home.devices
                ],
            }
        ]
        if previous_end is not None:
            for device in home.devices:
                before = known.get(device.key)
                if before is None:
                    continue
                for change in _gap_changes(before, window.tracked[device.key]):
                    items.append(
                        {
                            "t": utc_text(start),
                            "type": "change",
                            "device": _device_of(device.key, window.tracked[device.key]),
                            **change,
                            "source": "unknown",
                            "found": "at_reconnect",
                            "between": {"from": utc_text(previous_end), "to": utc_text(start)},
                        }
                    )
        try:
            self._writer.append(items)
        except OSError as exc:
            self._not_writable(exc)
            raise _NotWritable from None
        self._window = window
        _LOGGER.info("Monitoring window started")
        self._write_status()

    async def _monitor(self, feed: LiveFeed) -> EndReason:
        loop = asyncio.get_running_loop()
        next_status = loop.time() + self._timings.status
        next_refresh = loop.time() + self._timings.refresh
        messages = aiter(feed)
        while True:
            wait = max(0.0, min(next_status, next_refresh) - loop.time())
            item = None
            try:
                async with asyncio.timeout(wait):
                    item = await anext(messages)
            except TimeoutError:
                pass
            except LiveFeedEnded as ended:
                return ended.reason
            try:
                if item is not None:
                    self._take(item)
                now = loop.time()
                if now >= next_status:
                    next_status = now + self._timings.status
                    self._write_status()
                if now >= next_refresh:
                    next_refresh = now + self._timings.refresh
                    reason = await self._refresh(feed)
                    if reason is not None:
                        return reason
            except _NotWritable:
                return "history_not_writable"

    def _take(self, item: Alive | Observation) -> None:
        window = self._window
        if window is None:
            return
        window.last_alive = max(window.last_alive, item.at)
        if isinstance(item, Observation):
            self._observe(window, item)

    def _observe(self, window: _Window, seen: Observation) -> None:
        tracked = window.tracked.get(seen.key)
        if tracked is None:
            return  # removed from the home since; its messages are ignored
        at = max(seen.at, window.start)  # held during the baseline read: the window's start
        source, via = _SOURCES[seen.source]
        items = [
            {
                "t": utc_text(at),
                "type": "change",
                "device": _device_of(seen.key, tracked),
                **change,
                "source": source,
                "via": via,
                "found": "live",
            }
            for change in _derive(tracked, seen)
        ]
        tracked.last_message = seen.at
        self._append(items)

    def _append(self, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        try:
            self._writer.append(items)
        except OSError as exc:
            self._not_writable(exc)
            raise _NotWritable from None
        if self._window is not None:
            self._window.last_written = self._clock()

    def _not_writable(self, exc: OSError) -> None:
        window = self._window
        if isinstance(exc, SharedFile):
            _LOGGER.error("History file %s is readable by others; recording stopped",
                          self._writer.path.name)  # fmt: skip
        else:
            _LOGGER.error("The history could not be written (%s); recording stopped",
                          type(exc).__name__)  # fmt: skip
        if window is not None:
            end = min(window.end, window.last_written)
            self._pending_end = _end_line(max(end, window.start), window.start,
                                          "history_not_writable")  # fmt: skip
            self._window = None
        self._set_state("history_not_writable")

    async def _until_writable(self) -> None:
        while True:
            try:
                if self._pending_end is not None:
                    self._writer.append([self._pending_end])
                    self._pending_end = None
                    _LOGGER.info("The history can be written again")
                    return
                if self._writer.writable():
                    return
            except OSError:
                pass
            self._set_state("history_not_writable")
            await asyncio.sleep(self._timings.history_retry)

    def _end_window(self, reason: EndReason) -> None:
        window, self._window = self._window, None
        if window is None:
            return
        try:
            self._writer.append([_end_line(window.end, window.start, reason)])
        except OSError as exc:
            self._window = window
            self._not_writable(exc)
            return
        _LOGGER.info("Monitoring window ended (%s)", reason)
        self._write_status(confirmed=window.end, started=window.start)

    async def _refresh(self, feed: LiveFeed) -> EndReason | None:
        """Read the home again: follow new, removed and renamed devices, then compare
        the tracked state with the read."""
        window = self._window
        if window is None:
            return None
        for item in feed.pending():
            self._take(item)
        try:
            home = await self._read_home()
        except _Failed as failure:
            _LOGGER.warning("The hourly home read failed (%s); the connection is kept",
                            failure.why)  # fmt: skip
            return None
        for item in feed.pending():
            self._take(item)
        devices = {d.key: d for d in home.devices}
        now = self._clock()
        found: list[dict[str, Any]] = []
        for key, tracked in list(window.tracked.items()):
            device = devices.get(key)
            if device is None:
                del window.tracked[key]
                continue
            quiet = tracked.last_message is None or now - tracked.last_message >= QUIET
            fresh = _Tracked.of(device)
            if quiet and tracked.on is not None:
                since = tracked.last_message or window.start
                for change in _gap_changes(tracked.record(occupancy=False) or {}, fresh):
                    found.append(
                        {
                            "t": utc_text(now),
                            "type": "change",
                            "device": _device_of(key, fresh),
                            **change,
                            "source": "unknown",
                            "found": "in_read",
                            "between": {"from": utc_text(since), "to": utc_text(now)},
                        }
                    )
            occupied = tracked.occupied
            tracked.adopt(device)
            tracked.occupied = occupied
        for key, device in devices.items():
            if key not in window.tracked:
                window.tracked[key] = _Tracked.of(device)
        self.time_zone = home.time_zone
        self._append(found)
        try:
            await feed.subscribe(home.devices)
        except LiveFeedEnded as ended:
            return ended.reason
        self.devices_not_monitored = feed.devices_not_monitored
        if found:
            _LOGGER.warning("The live connection missed %d changes; reconnecting", len(found))
            return "missed_change"
        return None

    # --- the status file -------------------------------------------------------------

    def _set_state(self, state: str, next_attempt: datetime | None = None) -> None:
        self._state, self._next_attempt = state, next_attempt
        self._write_status()

    def _write_status(
        self, *, confirmed: datetime | None = None, started: datetime | None = None
    ) -> None:
        window = self._window
        status: dict[str, Any] = {
            "state": self.state,
            "window_started": utc_text(window.start) if window else None,
            "confirmed_until": utc_text(window.end) if window else None,
            "updated": utc_text(self._clock()),
        }
        if window is None and started is not None and confirmed is not None:
            status["window_started"], status["confirmed_until"] = (
                utc_text(started),
                utc_text(confirmed),
            )
        if self._next_attempt is not None and window is None:
            status["next_attempt"] = utc_text(self._next_attempt)
        if self.devices_not_monitored:
            status["devices_not_monitored"] = self.devices_not_monitored
        try:
            write_status(self._settings.monitoring_status_path, status)
            self._status_failed = False
        except OSError as exc:
            if not self._status_failed:
                _LOGGER.warning("The monitoring status could not be written (%s)",
                                type(exc).__name__)  # fmt: skip
            self._status_failed = True


# --- deriving changes -------------------------------------------------------------------


def _device_of(key: str, tracked: _Tracked) -> dict[str, str]:
    return {"key": key, "name": tracked.name, "room": tracked.room, "kind": tracked.kind}


def _end_line(end: datetime, start: datetime, reason: str) -> dict[str, Any]:
    return {
        "t": utc_text(end),
        "type": "window_ended",
        "started": utc_text(start),
        "reason": reason,
    }


def _derive(tracked: _Tracked, seen: Observation) -> list[dict[str, Any]]:
    """The changes one message shows against the tracked record, which it updates."""
    changes: list[dict[str, Any]] = []
    previous = tracked.record()
    level_shown = (tracked.control == "dimmer" and seen.brightness is not None) or (
        tracked.control == "fan_speeds" and seen.speed is not None
    )
    level_differs = (tracked.control == "dimmer" and seen.brightness != tracked.brightness) or (
        tracked.control == "fan_speeds"
        and (seen.speed, seen.speed_exact) != (tracked.speed, tracked.speed_exact)
    )

    def take_level() -> None:
        if tracked.control == "dimmer" and seen.brightness is not None:
            tracked.brightness = seen.brightness
        elif tracked.control == "fan_speeds" and seen.speed is not None:
            tracked.speed, tracked.speed_exact = seen.speed, seen.speed_exact

    if seen.on is not None and seen.on != tracked.on:
        tracked.on = seen.on
        take_level()
        change: dict[str, Any] = {"change": "on" if seen.on else "off"}
        if seen.on:
            change.update(tracked.level())
        changes.append({**change, "previous": previous})
    elif level_shown and level_differs:
        if seen.on is not None:
            tracked.on = seen.on
        take_level()
        if tracked.on is True:
            name = "brightness" if tracked.control == "dimmer" else "speed"
            changes.append({"change": name, **tracked.level(), "previous": previous})
    if seen.occupied is not None and seen.occupied != tracked.occupied:
        before = tracked.record() if tracked.occupied is not None else None
        tracked.occupied = seen.occupied
        changes.append({"change": "occupied" if seen.occupied else "empty", "previous": before})
    return changes


def _gap_changes(before: dict[str, Any], now: _Tracked) -> list[dict[str, Any]]:
    """The change a read shows against an earlier record: on or off (carrying the
    level), or a new brightness or speed while on. Occupancy is not compared."""
    if not before or not isinstance(before.get("on"), bool) or now.on is None:
        return []
    previous = {k: v for k, v in before.items() if k != "occupied"}
    if before["on"] != now.on:
        change: dict[str, Any] = {"change": "on" if now.on else "off"}
        if now.on:
            change.update(now.level())
        return [{**change, "previous": previous}]
    if not now.on:
        return []
    if now.control == "dimmer" and now.brightness is not None:
        if before.get("brightness") != now.brightness:
            return [{"change": "brightness", **now.level(), "previous": previous}]
    if now.control == "fan_speeds" and now.speed is not None:
        if (before.get("speed"), before.get("speed_exact", True)) != (now.speed, now.speed_exact):
            return [{"change": "speed", **now.level(), "previous": previous}]
    return []


def _last_known(lines: Sequence[Line]) -> tuple[dict[str, dict[str, Any]], datetime | None]:
    """Each device's last known record (the last window's baseline plus the changes
    recorded after it), and when that window ended."""
    windows = windows_of(lines)
    if not windows:
        return {}, None
    last = windows[-1]
    known = {
        entry["key"]: dict(entry["record"])
        for entry in last.baseline
        if isinstance(entry, dict) and isinstance(entry.get("record"), dict)
    }
    for line in lines:
        item = line.item
        if line.type != "change" or line.at < last.start or item["change"] not in STATE_CHANGES:
            continue
        record = known.get(item["device"]["key"])
        if record is None:
            continue
        change = item["change"]
        if change in ("on", "off"):
            record["on"] = change == "on"
        for name in ("brightness", "speed", "speed_exact"):
            if name in item:
                record[name] = item[name]
    return known, last.end or last.start


# --- running the recorder on its own ----------------------------------------------------


async def stop_recorder(task: asyncio.Task[None], limit: float) -> None:
    """Cancel the recorder and wait for it to close the connection, end the window and
    release the lock, at most *limit* seconds."""
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=limit)
    if not done:
        _LOGGER.error("The recorder did not stop in time")
    elif not task.cancelled() and task.exception() is not None:
        _LOGGER.error("The recorder failed (%s)", type(task.exception()).__name__)
