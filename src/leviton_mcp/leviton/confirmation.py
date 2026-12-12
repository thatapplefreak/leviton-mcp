"""The confirmation rule: whether a device's own message confirmed a command.

This is the only place that decides "confirmed" (``docs/adr/0003``). It is built from
the confirmed observations in ``research/API.md``: one command gives the cloud's echo
at once, carrying the changed field and ``client_id``, and about a second later the
device's report, carrying ``rssi`` and a newer ``lastUpdated`` but no ``power`` or
``brightness``. The report does not arrive every time.

Unverified: that the device's report never carries ``client_id``, and that a report
arriving within the wait came from this command rather than from a wall press at the
same moment. A better signal, when one is found, replaces this function.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Literal

Verdict = Literal["confirmed", "different"]


def device_message(notification: Any, switch_id: str) -> Mapping[str, Any] | None:
    """The ``data`` of *notification* if it is the device's own message, else None.

    The cloud's echo (with ``client_id``) is never the device's message.
    """
    if not isinstance(notification, Mapping):
        return None
    data = notification.get("data")
    if (
        notification.get("event") != "saved"
        or notification.get("modelName") != "IotSwitch"
        or str(notification.get("modelId")) != switch_id
        or not isinstance(data, Mapping)
        or "client_id" in data
    ):
        return None
    return data


def verdict(
    sent: Mapping[str, Any], notifications: Iterable[Any], switch_id: str
) -> Verdict | None:
    """Decide from what was sent and the notifications that arrived since the first
    request, in order. None: no device message yet.

    The first device message decides. If it carries ``power`` or ``brightness`` (never
    seen in testing) and that contradicts what was sent, the device reported a
    different state. Housekeeping fields are ignored.
    """
    for notification in notifications:
        data = device_message(notification, switch_id)
        if data is None:
            continue
        for field in ("power", "brightness"):
            if field in sent and field in data and data[field] != sent[field]:
                return "different"
        return "confirmed"
    return None
