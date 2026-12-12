"""The kind override file: the owner's corrections of device kinds, kept on the host.

``kind-overrides.json`` in the config directory::

    {"version": 1, "overrides": {"Den Hearth": "open_flame_appliance"}}

Names match device names with case ignored. A missing file means no overrides. The
file is read again on every call that reports kinds, so hand edits apply at once.
A broken file, or one others can read or change, is refused rather than half used:
a typo must not quietly turn a fireplace back into an appliance.

``set_device_kind`` rewrites the whole file through ``save_kind_overrides``: entries
sorted by name with case ignored, two-space indent. Hand formatting is not kept; the
content is. It never writes over a file that does not load.
"""

from __future__ import annotations

import json
import stat
from dataclasses import dataclass
from pathlib import Path

from leviton_mcp import errors
from leviton_mcp.brand import KINDS, Kind
from leviton_mcp.errors import HomeError
from leviton_mcp.private_files import file_problem, write_private_file

VERSION = 1


@dataclass(frozen=True)
class KindOverride:
    name: str  # as written in the file
    kind: Kind


class _RepeatedName(ValueError):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


def _no_repeats(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """JSON objects whose keys repeat are refused, not silently collapsed."""
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _RepeatedName(key)
        result[key] = value
    return result


def _invalid(path: Path, problem: str) -> HomeError:
    return file_problem(
        errors.CONFIG_INVALID, "Kind override file", path, f"is refused: {problem}."
    )


def load_kind_overrides(path: Path) -> dict[str, KindOverride]:
    """The overrides by case-folded device name. Raises ``CONFIG_INVALID``."""
    try:
        info = path.stat()
    except FileNotFoundError:
        return {}
    except OSError:
        raise _invalid(path, "it cannot be read") from None
    if not stat.S_ISREG(info.st_mode):
        raise _invalid(path, "it is not a regular file")
    if info.st_mode & 0o077:
        raise _invalid(
            path, f"others can read or change it. Make it private: chmod 600 {path.name}"
        )
    try:
        document = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_no_repeats)
    except _RepeatedName as repeated:
        raise _invalid(path, f"{repeated.name!r} appears twice") from None
    except OSError:
        raise _invalid(path, "it cannot be read") from None
    except ValueError:
        raise _invalid(path, "it is not valid JSON") from None
    if not isinstance(document, dict) or document.get("version") != VERSION:
        raise _invalid(path, f'it must be a JSON object with "version": {VERSION}')
    entries = document.get("overrides")
    if not isinstance(entries, dict):
        raise _invalid(path, '"overrides" must be an object of device name to kind')
    overrides: dict[str, KindOverride] = {}
    for name, kind in entries.items():
        if not name.strip():
            raise _invalid(path, "a device name is empty")
        if kind not in KINDS:
            raise _invalid(path, f"the kind for {name!r} must be one of {', '.join(KINDS)}")
        folded = name.strip().casefold()
        if folded in overrides:
            raise _invalid(path, f"two names differ only in case: {name!r}")
        overrides[folded] = KindOverride(name, kind)
    return overrides


def save_kind_overrides(path: Path, overrides: list[KindOverride]) -> None:
    """Write *overrides* as the whole file: mode 0600 in a 0700 directory, atomically.

    Raises ``INTERNAL`` with a fixed message if it cannot be written.
    """
    entries = {o.name: o.kind for o in sorted(overrides, key=lambda o: o.name.casefold())}
    text = json.dumps({"version": VERSION, "overrides": entries}, indent=2, ensure_ascii=False)
    try:
        write_private_file(path, text + "\n")
    except OSError:
        raise file_problem(
            errors.INTERNAL, "Kind override file", path, "could not be written."
        ) from None
