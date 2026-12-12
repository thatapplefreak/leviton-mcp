"""The `set_device_kind` tool: set or remove one device's kind override.

It changes a file on the host, never the home: it is not a command, is not counted by
the cap and opens no live connection. The name must be a real device name (case
ignored); removing may also name an override that matches no device, so a renamed
device's old entry can be cleaned up. A file that does not load is refused and left as
it is, so the owner's hand edits are never overwritten. Every other entry is kept.
"""

from __future__ import annotations

import asyncio
from typing import Any

from leviton_mcp import errors
from leviton_mcp.brand import Brand, Device, Kind
from leviton_mcp.commands import effective_kind
from leviton_mcp.config import Settings
from leviton_mcp.errors import HomeError
from leviton_mcp.kind_overrides import KindOverride, load_kind_overrides, save_kind_overrides
from leviton_mcp.tools import folded, listing

NO_OVERRIDE = "no_override"


def _source(device: Device, overrides: dict[str, KindOverride]) -> str:
    if folded(device.name) in overrides:
        return "override"
    return "icon" if device.kind_from_icon else "default"


class KindTool:
    def __init__(self, brand: Brand, settings: Settings) -> None:
        self._brand = brand
        self._settings = settings
        self._lock = asyncio.Lock()

    async def set_device_kind(self, device: str, kind: str) -> dict[str, Any]:
        if not device.strip():
            raise HomeError(errors.INVALID_ARGUMENT, "The device name is empty.")
        path = self._settings.kind_overrides_path
        async with self._lock:
            before = load_kind_overrides(path)
            home = await self._brand.read_home()
            key = folded(device)
            matches = sorted(
                (d for d in home.devices if folded(d.name) == key),
                key=lambda d: (d.room.casefold(), d.name.casefold()),
            )
            device_names = {folded(d.name) for d in home.devices}
            unmatched = [o.name for k, o in before.items() if k not in device_names]
            if not matches and not (kind == NO_OVERRIDE and key in before):
                message = f"No device is named {device!r}. The devices are: " + listing(
                    d.name for d in home.devices
                )
                if kind == NO_OVERRIDE:
                    message += f". Overrides that match no device: {listing(unmatched)}"
                raise HomeError(errors.UNKNOWN_DEVICE, message + ".")
            after = dict(before)
            if kind == NO_OVERRIDE:
                after.pop(key, None)
            else:
                after[key] = KindOverride(matches[0].name, _kind(kind))
            # The same kind under a name differing only in case is not a change.
            changed = {k: o.kind for k, o in after.items()} != {
                k: o.kind for k, o in before.items()
            }
            if changed:
                save_kind_overrides(path, list(after.values()))
        return _result(device, matches, before, after, changed)


def _kind(value: str) -> Kind:
    for kind in ("light", "fan", "appliance", "open_flame_appliance"):
        if value == kind:
            return kind
    raise HomeError(errors.INVALID_ARGUMENT, f"Unknown kind {value!r}.")


def _result(
    asked: str,
    matches: list[Device],
    before: dict[str, KindOverride],
    after: dict[str, KindOverride],
    changed: bool,
) -> dict[str, Any]:
    key = folded(asked)
    if matches:
        name = matches[0].name
        previous_kind: str = effective_kind(matches[0], before)
        previous_source = _source(matches[0], before)
    else:  # an override that matches no device, removed
        name = before[key].name
        previous_kind, previous_source = before[key].kind, "override"
    result: dict[str, Any] = {
        "device": name,
        "devices": [
            {
                "name": d.name,
                "room": d.room,
                "kind": effective_kind(d, after),
                "kind_source": _source(d, after),
            }
            for d in matches
        ],
        "previous_kind": previous_kind,
        "previous_kind_source": previous_source,
        "changed": changed,
    }
    flame = "open_flame_appliance"
    now_flame = [d.name for d in matches if effective_kind(d, after) == flame
                 and effective_kind(d, before) != flame]  # fmt: skip
    no_longer = [d.name for d in matches if effective_kind(d, before) == flame
                 and effective_kind(d, after) != flame]  # fmt: skip
    if now_flame:
        result["note"] = f"Turning {now_flame[0]} on will now return a flame warning."
    elif no_longer:
        result["note"] = f"Turning {no_longer[0]} on will no longer return a flame warning."
    return result
