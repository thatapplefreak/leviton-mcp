"""A device's kind from the icon the owner picked in the My Leviton app (``customType``).

The icon names come from the web app's own list. Generic icons describe the control
rather than what it powers, so they fall back to the default rule.
"""

from __future__ import annotations

from leviton_mcp.brand import Kind

ICON_KINDS: dict[str, Kind] = {
    "ceiling-fan": "fan",
    "fireplace": "open_flame_appliance",
    **dict.fromkeys(
        (
            "exhaust-fan",
            "coffee",
            "fountain",
            "garage",
            "gate",
            "gfci-outlet",
            "outdoor-plugin",
            "plugin",
            "receptacle",
            "pool",
            "straightener",
            "schlage-lock",
            "evse-charger",
            "battery-circuit",
            "breaker",
            "bridge",
            "load-center",
            "ldata",
            "lwhem",
        ),
        "appliance",
    ),
    **dict.fromkeys(
        (
            "architect-lamp",
            "bulb",
            "led-bulb",
            "cabinet",
            "chandelier",
            "christmas-lights",
            "entryway-light",
            "eyeball-light",
            "flood-double",
            "flood-single",
            "floor-lamp",
            "flush-mount",
            "outdoor-lamp",
            "pendant",
            "recessed",
            "recessed-group",
            "sconce-indoor",
            "sconce-outdoor",
            "string-lights",
            "table-lamp",
            "torchiere-lamp",
            "track-lights",
            "tree",
            "uplight",
            "vanity",
            "walkway-lights",
        ),
        "light",
    ),
}

GENERIC_ICONS = frozenset(
    {
        "default",
        "switch",
        "dimmer",
        "motion-sensor",
        "modular-dimmer",
        "modular-switch",
        "voice-dimmer",
        "scene-controller-switch",
        "scene-controller-switch-no-load",
    }
)


def kind_for(icon: object, fan_controller: bool) -> tuple[Kind, bool]:
    """The kind, and whether it came from a recognised icon (False: the default rule).

    A generic or missing icon gives Light; an icon not in the list gives Appliance, so
    an unknown load is never one of "the lights". A fan-speed controller is a Fan
    unless its icon says otherwise.
    """
    if isinstance(icon, str) and icon in ICON_KINDS:
        return ICON_KINDS[icon], True
    if fan_controller:
        return "fan", False
    if icon is None or icon == "" or icon in GENERIC_ICONS:
        return "light", False
    return "appliance", False
