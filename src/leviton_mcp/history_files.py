"""The history's files in the state directory, all private (0600 in a 0700 directory).

- ``history.jsonl``: JSON Lines, appended by the recording process only. Three kinds of
  line, all with ``t`` (UTC, milliseconds, ``Z``) and ``type``:

  - ``change``: one change (``device`` with key, name, room and the brand's kind,
    ``change``, levels, ``previous``, ``source``, ``via``, ``found``, ``between``);
  - ``window_started``: a monitoring window began, with the home's time zone and the
    baseline (each device's key, name, room, kind, control and on/off, brightness and
    speed; never occupancy);
  - ``window_ended``: with the ``started`` time of its start line and the ``reason``.

- ``monitoring-status.json``: what the recorder is doing now, rewritten atomically.
  Other processes learn from it whether monitoring is happening, and a crash is bounded
  by its ``confirmed_until``.
- ``recorder.lock``: an OS advisory lock held by the one recording process.

Device changes are kept 90 days and occupancy changes 7 days. Readers apply the same
cut-offs on every read, so nothing older is ever shown even from a file not yet pruned.
Lines that cannot be read are skipped and counted, never trusted. A file others can read
is refused. Nothing here logs a line's content or a path's directory.
"""

from __future__ import annotations

import errno
import fcntl
import json
import logging
import os
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from leviton_mcp import errors
from leviton_mcp.errors import HomeError
from leviton_mcp.private_files import ensure_private_dir, write_private_file
from leviton_mcp.times import from_utc_text

_LOGGER = logging.getLogger(__name__)

DEVICE_RETENTION = timedelta(days=90)
OCCUPANCY_RETENTION = timedelta(days=7)
STATE_CHANGES = frozenset({"on", "off", "brightness", "speed"})
OCCUPANCY_CHANGES = frozenset({"occupied", "empty"})
SOURCES = frozenset({"this_server", "elsewhere", "unknown"})
FOUND = frozenset({"live", "at_reconnect", "in_read"})

HISTORY_FILE = "History file"
STATUS_FILE = "Monitoring status file"
LOCK_FILE = "Recorder lock file"


class SharedFile(Exception):  # noqa: N818
    """A history file others can read: refused, not trusted."""

    def __init__(self, what: str, path: Path) -> None:
        super().__init__(what)
        self.what = what
        self.path = path

    def error(self) -> HomeError:
        name = self.path.name
        return HomeError(
            errors.CONFIG_INVALID,
            f"{self.what} {name} is readable by others. Make it private: chmod 600 {name}",
        )


def unreadable(what: str, path: Path) -> HomeError:
    return HomeError(errors.CONFIG_INVALID, f"{what} {path.name} cannot be read.")


def _shared(mode: int) -> bool:
    return bool(mode & 0o077)


# --- lines ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Line:
    at: datetime
    item: dict[str, Any]

    @property
    def type(self) -> str:
        return self.item["type"]


def _text(value: Any) -> bool:
    return isinstance(value, str)


def _valid_record(value: Any) -> bool:
    return isinstance(value, dict) and isinstance(value.get("on"), bool)


def _valid(item: Any) -> datetime | None:
    """The line's time, when the line is complete and well formed."""
    if not isinstance(item, dict):
        return None
    at = from_utc_text(item.get("t"))
    if at is None:
        return None
    kind = item.get("type")
    if kind == "change":
        device = item.get("device")
        if not (
            isinstance(device, dict)
            and all(_text(device.get(k)) for k in ("key", "name", "room", "kind"))
            and item.get("change") in STATE_CHANGES | OCCUPANCY_CHANGES
            and item.get("source") in SOURCES
            and item.get("found") in FOUND
            and (item.get("previous") is None or _valid_record(item.get("previous")))
        ):
            return None
        if item["found"] != "live":
            between = item.get("between")
            if not isinstance(between, dict) or None in (
                from_utc_text(between.get("from")),
                from_utc_text(between.get("to")),
            ):
                return None
        return at
    if kind == "window_started":
        baseline = item.get("baseline")
        if not _text(item.get("time_zone")) or not isinstance(baseline, list):
            return None
        for entry in baseline:
            if not (
                isinstance(entry, dict)
                and all(_text(entry.get(k)) for k in ("key", "name", "room", "kind"))
                and _valid_record(entry.get("record"))
            ):
                return None
        return at
    if kind == "window_ended":
        if from_utc_text(item.get("started")) is None or not _text(item.get("reason")):
            return None
        return at
    return None


def parse_lines(text: str) -> tuple[list[Line], int]:
    """Every readable line in time order (stable), and how many could not be read."""
    lines, bad = [], 0
    for raw in text.splitlines():
        if not raw.strip():
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            bad += 1
            continue
        at = _valid(item)
        if at is None:
            bad += 1
            continue
        lines.append(Line(at, item))
    lines.sort(key=lambda line: line.at)
    return lines, bad


def retained(lines: list[Line], now: datetime) -> list[Line]:
    """The lines within retention: device changes and window lines 90 days back,
    occupancy changes 7 days back, and the newest window start older than 90 days when
    its window reaches into them."""
    device_cut, occupancy_cut = now - DEVICE_RETENTION, now - OCCUPANCY_RETENTION
    ends = {
        from_utc_text(line.item["started"]): line.at
        for line in lines
        if line.type == "window_ended"
    }
    older_start: Line | None = None
    for line in lines:
        if line.type == "window_started" and line.at < device_cut:
            end = ends.get(line.at)
            if end is None or end >= device_cut:
                older_start = line
    kept = []
    for line in lines:
        if line.type == "change":
            cut = occupancy_cut if line.item["change"] in OCCUPANCY_CHANGES else device_cut
            if line.at >= cut:
                kept.append(line)
        elif line.at >= device_cut or line is older_start:
            kept.append(line)
    return kept


def dump(item: dict[str, Any]) -> str:
    return json.dumps(item, separators=(",", ":"), ensure_ascii=False) + "\n"


# --- windows ----------------------------------------------------------------------------


@dataclass
class Window:
    start: datetime
    end: datetime | None  # None while open
    reason: str | None
    time_zone: str
    baseline: list[dict[str, Any]] = field(default_factory=list)


def windows_of(lines: Iterable[Line]) -> list[Window]:
    """The monitoring windows, oldest first. A start that is followed by another start
    without an end ended unexpectedly, at its last change or else at its start."""
    found: list[Window] = []
    last_change: datetime | None = None
    for line in lines:
        if line.type == "window_started":
            if found and found[-1].end is None:
                found[-1].end = max(last_change or found[-1].start, found[-1].start)
                found[-1].reason = "stopped_unexpectedly"
            found.append(Window(line.at, None, None, line.item["time_zone"], line.item["baseline"]))
            last_change = None
        elif line.type == "window_ended":
            started = from_utc_text(line.item["started"])
            for window in reversed(found):
                if window.start == started and window.end is None:
                    window.end, window.reason = line.at, line.item["reason"]
                    break
        elif line.type == "change":
            last_change = line.at
    return found


# --- the history file -------------------------------------------------------------------


@dataclass
class History:
    exists: bool
    lines: list[Line]
    unreadable: int


def read_history(path: Path, now: datetime) -> History:
    """The retained lines of the history file. Raises ``CONFIG_INVALID`` for a file
    others can read or one that cannot be read; a missing file is an empty history."""
    try:
        if _shared(path.stat().st_mode):
            raise SharedFile(HISTORY_FILE, path).error()
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return History(False, [], 0)
    except OSError:
        raise unreadable(HISTORY_FILE, path) from None
    lines, bad = parse_lines(text)
    return History(True, retained(lines, now), bad)


class HistoryWriter:
    """Appends to and prunes the history file. Used by the recording process only;
    appends and pruning never interleave."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def check_private(self) -> None:
        """Raise ``SharedFile`` if the history file exists and others can read it."""
        try:
            mode = self._path.stat().st_mode
        except FileNotFoundError:
            return
        if _shared(mode):
            raise SharedFile(HISTORY_FILE, self._path)

    def append(self, items: Iterable[dict[str, Any]]) -> None:
        """Append lines. Raises ``OSError`` (``SharedFile`` included) when they cannot
        be written."""
        text = "".join(dump(item) for item in items)
        with self._lock:
            ensure_private_dir(self._path.parent)
            descriptor = os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                if _shared(os.fstat(descriptor).st_mode):
                    raise SharedFile(HISTORY_FILE, self._path)
                data = text.encode("utf-8")
                while data:
                    written = os.write(descriptor, data)
                    data = data[written:]
            finally:
                os.close(descriptor)

    def writable(self) -> bool:
        """Whether a line could be appended now, without writing one."""
        try:
            with self._lock:
                ensure_private_dir(self._path.parent)
                descriptor = os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try:
                    return not _shared(os.fstat(descriptor).st_mode)
                finally:
                    os.close(descriptor)
        except OSError:
            return False

    def read_all(self) -> tuple[list[Line], int]:
        """Every readable line (not cut to retention), and the unreadable count."""
        self.check_private()
        try:
            text = self._path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return [], 0
        return parse_lines(text)

    def prune(self, now: datetime) -> None:
        """Rewrite the file keeping only what retention allows; unreadable lines go too."""
        with self._lock:
            lines, bad = self.read_all()
            kept = retained(lines, now)
            if len(kept) == len(lines) and not bad:
                return
            removed = sum(1 for line in lines if line.type == "change") - sum(
                1 for line in kept if line.type == "change"
            )
            write_private_file(self._path, "".join(dump(line.item) for line in kept))
        _LOGGER.info("History pruned: %d changes removed", removed)
        if bad:
            _LOGGER.info("History pruned: %d lines that could not be read removed", bad)


# --- the status file --------------------------------------------------------------------


def write_status(path: Path, status: dict[str, Any]) -> None:
    """Raises ``OSError`` when it cannot be written."""
    write_private_file(path, json.dumps(status, separators=(",", ":")) + "\n")


def read_status(path: Path) -> dict[str, Any] | None:
    """The status, or None when there is none or it cannot be parsed. Raises
    ``CONFIG_INVALID`` for a file others can read or one that cannot be read."""
    try:
        if _shared(path.stat().st_mode):
            raise SharedFile(STATUS_FILE, path).error()
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        raise unreadable(STATUS_FILE, path) from None
    try:
        status = json.loads(text)
    except ValueError:
        return None
    return status if isinstance(status, dict) else None


def status_time(status: dict[str, Any] | None, name: str) -> datetime | None:
    return from_utc_text(status.get(name)) if status else None


# --- the recorder lock ------------------------------------------------------------------


class RecorderLock:
    """An exclusive, non-blocking OS advisory lock on ``recorder.lock``, held for the
    life of the recording process and released by the OS if it dies."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._descriptor: int | None = None

    @property
    def held(self) -> bool:
        return self._descriptor is not None

    def acquire(self) -> bool:
        """True once held. False when another process holds it. Raises ``SharedFile``
        for a lock file others can read, ``OSError`` when it cannot be opened."""
        if self._descriptor is not None:
            return True
        ensure_private_dir(self._path.parent)
        descriptor = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if _shared(os.fstat(descriptor).st_mode):
                raise SharedFile(LOCK_FILE, self._path)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            return False
        except BaseException:
            os.close(descriptor)
            raise
        self._descriptor = descriptor
        return True

    def release(self) -> None:
        descriptor, self._descriptor = self._descriptor, None
        if descriptor is not None:
            os.close(descriptor)


def held_by_another(path: Path) -> bool:
    """Whether a process holds the recorder lock. Probed with a shared lock taken and
    released at once; nothing is created or written."""
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError as exc:
        return exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN)
    finally:
        os.close(descriptor)  # releases the probe at once
    return False
