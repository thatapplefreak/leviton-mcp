"""Fan speeds as brightness levels, shared by reads, commands and the live connection."""

from __future__ import annotations

from leviton_mcp.brand import Speed

# Speed levels confirmed live: 25, 50, 75 and 100. In-between levels go to the nearest.
_SPEED_LEVELS: tuple[tuple[int, Speed], ...] = ((25, "low"), (50, "medium"), (75, "high"))
SPEED_LEVEL: dict[Speed, int] = {"low": 25, "medium": 50, "high": 75, "max": 100}


def speed_of(level: int) -> tuple[Speed, bool]:
    """The speed a fan's stored level stands for, and whether the level is exactly it."""
    for top, speed in _SPEED_LEVELS:
        if level <= top + 12:  # 25..37 low, 38..62 medium, 63..87 high
            return speed, level == top
    return "max", level == 100
