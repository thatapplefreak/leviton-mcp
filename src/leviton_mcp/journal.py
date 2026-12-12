"""The command journal: a private, short-lived note of each command request sent.

``sent-commands.jsonl`` in the state directory, mode 0600, one line per request that any
process of this server handed to the network: the time (UTC, to the millisecond), the
device's key and the requested power or brightness. No name and no room. The recorder
reads it to tell "this server" from "elsewhere" (a request sent moments before a change
was seen), so commands from a stdio process count as this server's too.

Every append and every read holds an exclusive OS advisory lock on the file itself. The
appending process drops entries older than 10 minutes, rewriting the file in place under
the same lock (never renaming it, so every process keeps locking the same file).

Nothing here ever raises: a journal that cannot be written or read is a warning, and a
command goes on unchanged. Its calls wait briefly for the lock, so callers run them off
the event loop. A journal others can read is not trusted: appending to it is
refused and readers ignore it.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from leviton_mcp.private_files import ensure_private_dir
from leviton_mcp.times import Clock, from_utc_text, utc_text

_LOGGER = logging.getLogger(__name__)

LIFE = timedelta(minutes=10)
_LOCK_TRIES = 40  # non-blocking attempts, 5 ms apart: a command never waits long
_LOCK_PAUSE = 0.005


@dataclass(frozen=True)
class JournalEntry:
    at: datetime
    key: str
    power: bool | None = None  # a power request: on (True) or off (False)
    brightness: int | None = None  # a brightness request (a fan's speed is sent as one)


class _Shared(Exception):  # noqa: N818
    pass


@contextlib.contextmanager
def _locked(path: Path, flags: int) -> Iterator[int]:
    descriptor = os.open(path, flags, 0o600)
    try:
        if os.fstat(descriptor).st_mode & 0o077:
            raise _Shared
        for attempt in range(_LOCK_TRIES):
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if attempt == _LOCK_TRIES - 1:
                    raise
                time.sleep(_LOCK_PAUSE)
        yield descriptor
    finally:
        os.close(descriptor)  # releases the lock


def _parse(line: str) -> JournalEntry | None:
    try:
        item = json.loads(line)
    except ValueError:
        return None
    if not isinstance(item, dict) or not isinstance(item.get("key"), str):
        return None
    at = from_utc_text(item.get("t"))
    if at is None:
        return None
    power, brightness = item.get("power"), item.get("brightness")
    if isinstance(power, bool) and brightness is None:
        return JournalEntry(at, item["key"], power=power)
    if type(brightness) is int and power is None:
        return JournalEntry(at, item["key"], brightness=brightness)
    return None


def _line(entry: JournalEntry) -> str:
    item: dict[str, Any] = {"t": utc_text(entry.at), "key": entry.key}
    if entry.power is not None:
        item["power"] = entry.power
    else:
        item["brightness"] = entry.brightness
    return json.dumps(item, separators=(",", ":")) + "\n"


def _read_all(descriptor: int) -> list[str]:
    os.lseek(descriptor, 0, os.SEEK_SET)
    chunks = []
    while chunk := os.read(descriptor, 65536):
        chunks.append(chunk)
    return b"".join(chunks).decode("utf-8", errors="replace").splitlines()


class CommandJournal:
    def __init__(self, path: Path, clock: Clock) -> None:
        self._path = path
        self._clock = clock

    def append(self, key: str, *, power: bool | None = None, brightness: int | None = None) -> None:
        """Note one request about to be handed to the network. Never raises."""
        now = self._clock()
        entry = JournalEntry(now, key, power, brightness)
        try:
            ensure_private_dir(self._path.parent)
            with _locked(self._path, os.O_RDWR | os.O_CREAT) as descriptor:
                kept = [
                    line
                    for line in _read_all(descriptor)
                    if (parsed := _parse(line)) is not None and now - parsed.at <= LIFE
                ]
                text = "".join(f"{line}\n" for line in kept) + _line(entry)
                os.lseek(descriptor, 0, os.SEEK_SET)
                os.ftruncate(descriptor, 0)
                os.write(descriptor, text.encode("utf-8"))
        except _Shared:
            _LOGGER.warning(
                "Command journal %s is readable by others; not written to it", self._path.name
            )
        except Exception as exc:  # never let the journal change a command
            _LOGGER.warning(
                "Command journal %s could not be written (%s)", self._path.name, type(exc).__name__
            )

    def read(self) -> list[JournalEntry]:
        """The entries, oldest first; none when the journal cannot be read. Never raises."""
        try:
            with _locked(self._path, os.O_RDONLY) as descriptor:
                lines = _read_all(descriptor)
        except FileNotFoundError:
            return []
        except _Shared:
            _LOGGER.warning("Command journal %s is readable by others; ignored", self._path.name)
            return []
        except Exception as exc:
            _LOGGER.warning(
                "Command journal %s could not be read (%s)", self._path.name, type(exc).__name__
            )
            return []
        return [entry for line in lines if (entry := _parse(line)) is not None]
