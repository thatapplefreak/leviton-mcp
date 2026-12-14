"""A canned My Leviton cloud for tests: invented, brand-shaped replies.

Field names follow the confirmed responses in ``research/API.md``. Every name, ID
and reading here is made up. The fake records every request and fails the test on
any request that is not on the confirmed list, or that it has no reply for. It
accepts the confirmed writes: a PATCH of one switch with one allowed field, applied to
its switch records as the real cloud does (a brightness to a switch that is off records
it on at that level, confirmed on the models tested, unless a test says the switch
leaves it off), answered with the whole updated switch record; and the two circuit
PATCHes, answered with the whole circuit record with the request flag set and the remote
state unchanged, after which a scripted panel report changes the record when the panel's
circuit list is read.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx2

TOKEN = "tok-" + "a1b2c3d4" * 7  # invented, 60 characters
FRESH_TOKEN = "tok-" + "f0e1d2c3" * 7
USER_ID = "00000000-1111-2222-3333-444444444444"
ACCOUNT_ID = 3101
RESIDENCE_ID = 4101
TIME_ZONE = "America/Denver"
RATE = 0.16
HOUSE_HUB = "1000_AAAA_0001"
BARN_HUB = "1000_AAAA_0002"
EMAIL = "owner@example.com"
PASSWORD = "not-the-real-password"

# The confirmed requests, and nothing else (spec: "Requests the server may send").
ALLOWED = [
    ("POST", r"/api/Person/login"),
    ("GET", r"/api/Person/[^/]+/residentialPermissions"),
    ("GET", r"/api/ResidentialAccounts/[^/]+/residences"),
    ("GET", r"/api/Residences/[^/]+/iotSwitches"),
    ("GET", r"/api/Residences/[^/]+/residentialRooms"),
    ("GET", r"/api/Residences/[^/]+/iotWhems"),
    ("GET", r"/api/IotWhems/[^/]+/residentialBreakers"),
    ("GET", r"/api/IotWhems/[^/]+/iotCts"),
    ("GET", r"/api/Residences/getAllEnergyConsumptionFor(Day|Week|Month|Year)"),
    ("PATCH", r"/api/IotSwitches/[0-9]+"),
    ("PATCH", r"/api/ResidentialBreakers/[A-Za-z0-9]+"),
]
# The three confirmed switch bodies (spec: exactly one field each).
SWITCH_BODIES = ({"power": "ON"}, {"power": "OFF"})
# The two confirmed circuit bodies: one field each, always the JSON boolean true.
CIRCUIT_FIELDS = {"remoteTrip": "RemoteON", "remoteOn": "RemoteOFF"}  # field: state it needs


def login_response(token: str = TOKEN, created: str = "2026-03-09T15:00:00.000Z") -> dict:
    """The whole login response, as the research probe caches it."""
    return {
        "id": token,
        "ttl": 5_184_000,
        "created": created,
        "userId": USER_ID,
        "user": {"id": USER_ID, "email": EMAIL, "firstName": "Pat", "useTwoFactor": False},
    }


def switch(
    switch_id: int,
    name: str,
    model: str,
    icon: str | None,
    room_id: int | None,
    *,
    power: str = "OFF",
    brightness: int = 100,
    min_level: int = 1,
    max_level: int = 100,
    connected: bool = True,
    deleted: bool = False,
    occupied: bool | None = None,
) -> dict:
    return {
        "id": switch_id,
        "name": name,
        "model": model,
        "serial": f"SER{switch_id:07d}",
        "mac": f"00:00:5E:00:53:{switch_id % 256:02X}",
        "localIP": f"192.0.2.{switch_id % 250}",
        "connected": connected,
        "power": power,
        "brightness": brightness,
        "minLevel": min_level,
        "maxLevel": max_level,
        "canSetLevel": model != "D215S",
        "customType": icon,
        "residentialRoomId": room_id,
        "residenceId": RESIDENCE_ID,
        "rssi": -50,
        "deleted": deleted,
        "motionOccupied": occupied,  # null on every model without a motion sensor
        "lastUpdated": "2026-03-10T15:00:00.000Z",
    }


LANDING_ROOM_ID = 14
LANDING_LIGHT_ID = 205


def add_landing_light(cloud: FakeCloud, *, occupied: bool = False, power: str = "OFF") -> None:
    """An invented motion-sensing dimmer that reports occupancy, in its own room."""
    cloud.rooms.append({"id": LANDING_ROOM_ID, "name": "Landing", "residenceId": RESIDENCE_ID})
    cloud.switches.append(
        switch(LANDING_LIGHT_ID, "Landing Light", "D2MSD", "flush-mount", LANDING_ROOM_ID,
               power=power, brightness=60, occupied=occupied)
    )  # fmt: skip


def rooms() -> list[dict]:
    return [
        {"id": 11, "name": "Study", "residenceId": RESIDENCE_ID, "motionOccupied": False},
        {"id": 12, "name": "Den", "residenceId": RESIDENCE_ID, "motionOccupied": False},
        {"id": 13, "name": "Sunroom", "residenceId": RESIDENCE_ID, "motionOccupied": False},
    ]


def switches() -> list[dict]:
    return [
        switch(201, "Study Lamp", "D26HD", "table-lamp", 11, power="ON", brightness=40,
               min_level=10, max_level=90),
        switch(202, "Den Fan", "D24SF", "ceiling-fan", 12, power="ON", brightness=50,
               min_level=25),
        switch(203, "Den Hearth", "D215S", "switch", 12),
        switch(204, "Porch Light", "D215S", "sconce-outdoor", 13, connected=False),
    ]  # fmt: skip


def breaker(
    breaker_id: str,
    name: str,
    model: str,
    position: int,
    poles: int,
    amps: int,
    power: int | None,
    power2: int | None,
    hub: str,
    *,
    remote_capable: bool = True,
    handle: str = "ManualON",
    remote: str = "RemoteON",
    locked: bool = False,
) -> dict:
    """A circuit record. A smart model gets the remote fields (remote-capable unless said
    otherwise); an ordinary position (model ``NONE-…``) gets nulls, as seen."""
    smart = not model.startswith("NONE-")
    return {
        "id": breaker_id,
        "name": name,
        "model": model,
        "position": position,
        "poles": poles,
        "currentRating": amps,
        "power": power,
        "power2": power2,
        "rmsCurrent": 0,
        "rmsCurrent2": 0,
        "iotWhemId": hub,
        "serialNumber": f"SN-{breaker_id}",
        "lastUpdated": "2026-01-01T00:00:00.000Z",
        "canRemoteOn": remote_capable if smart else None,
        "currentState": handle if smart else None,
        "currentState2": "" if smart else None,
        "currentStatePrev": None,
        "remoteState": remote if smart else None,
        "remoteTrip": False if smart else None,
        "remoteOn": False if smart else None,
        "locked": locked,
    }


def hubs() -> list[dict]:
    return [
        {"id": HOUSE_HUB, "name": "House Panel", "model": "LWHEM", "connected": True,
         "localIP": "192.0.2.10", "residentialRoomId": 11},
        {"id": BARN_HUB, "name": "Barn Panel", "model": "LWHEM", "connected": True,
         "localIP": "192.0.2.11", "residentialRoomId": 13},
    ]  # fmt: skip


def breakers() -> dict[str, list[dict]]:
    return {
        HOUSE_HUB: [
            breaker("b11", "Water Heater", "LB120-DST", 3, 1, 20, 4, 0, HOUSE_HUB),
            breaker("b10", "Heat Pump", "LB230-GST", 1, 2, 30, 1510, 1490, HOUSE_HUB),
            breaker("b12", "Dryer", "NONE-2", 5, 2, 30, 77, 12, HOUSE_HUB),  # stray numbers
            breaker("b13", "", "NONE-1", 7, 1, 15, None, None, HOUSE_HUB),
        ],
        BARN_HUB: [
            breaker("b20", "Well Pump", "LB120-DST", 2, 1, 20, 640, None, BARN_HUB),
        ],
    }


def cts() -> dict[str, list[dict]]:
    return {
        HOUSE_HUB: [
            {"id": 31, "channel": 1, "usageType": "GRID_POWER", "activePower": 1200.4,
             "activePower2": 830.3, "iotWhemId": HOUSE_HUB},
            {"id": 32, "channel": 2, "usageType": "SUB_PANEL", "activePower": 640.0,
             "activePower2": 0.0, "iotWhemId": HOUSE_HUB},
            {"id": 33, "channel": 3, "usageType": "NOT_USED", "activePower": 0,
             "activePower2": 0, "iotWhemId": HOUSE_HUB},
        ],
        BARN_HUB: [
            {"id": 34, "channel": 1, "usageType": "NOT_USED", "activePower": 3.0,
             "activePower2": 0, "iotWhemId": BARN_HUB},
        ],
    }  # fmt: skip


def row(index: int, timestamp: str, kwh: float, cost: float) -> dict:
    return {
        "x": index,
        "timestamp": timestamp,
        "energyConsumption": kwh,
        "energyImport": 0,
        "total": kwh,
        "totalCost": cost,
    }


def hourly(day: str, values: list[float]) -> list[dict]:
    return [
        row(hour + 1, f"{day} {hour:02d}:00:00.000000000", kwh, round(kwh * RATE, 4))
        for hour, kwh in enumerate(values)
    ]


def daily(days: list[str], values: list[float], *, with_time: bool = True) -> list[dict]:
    suffix = " 00:00:00.000000000" if with_time else ""
    return [
        row(i + 1, f"{day}{suffix}", kwh, round(kwh * RATE, 4))
        for i, (day, kwh) in enumerate(zip(days, values, strict=True))
    ]


def energy(rows_for: Any) -> dict:
    """An energy answer. *rows_for(scale)* gives the rows; each part is scaled differently."""
    return {
        "totals": rows_for(1.0),
        HOUSE_HUB: {
            "totals": rows_for(0.8),
            "residentialBreakers": {"1": rows_for(0.5), "3": rows_for(0.1), "5": rows_for(0)},
            "iotCts": {"1": rows_for(1.0)},
        },
        BARN_HUB: {
            "totals": rows_for(0.2),
            "residentialBreakers": {"2": rows_for(0.2)},
            "iotCts": {"1": rows_for(0)},
        },
        "SER0000201": {"totals": rows_for(0)},
    }


@dataclass
class Sent:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: Any
    at: float = field(default_factory=time.monotonic)


def is_confirmed_circuit_body(body: Any) -> bool:
    """Exactly one field, ``remoteTrip`` or ``remoteOn``, whose value is the JSON boolean
    true (checked by identity: 1 and "true" are not it)."""
    if not isinstance(body, dict) or len(body) != 1:
        return False
    ((name, value),) = body.items()
    return name in CIRCUIT_FIELDS and value is True


@dataclass
class PanelReport:
    """How the fake panel reports after an accepted circuit PATCH, counted in reads of the
    circuit's panel list made after it. By default the second read shows the requested
    state (the first still shows the old one, as in the live test), and the request flag
    is reset."""

    after: int = 2  # the read on which the panel reports
    never: bool = False  # the panel never reports
    pending: bool = False  # the reads before then show the remote switch pending
    remote: str | None = None  # report this remote value instead of the requested one
    handle: str | None = None  # report this handle value (the remote unchanged unless given)
    missing: bool = False  # the circuit is missing from every read after the request


@dataclass(frozen=True)
class AppliedThen:
    """A circuit PATCH the cloud applies, then answers with *status*."""

    status: int


def is_confirmed_switch_body(body: Any) -> bool:
    if body in SWITCH_BODIES:
        return isinstance(body["power"], str)
    if not isinstance(body, dict) or set(body) != {"brightness"}:
        return False
    value = body["brightness"]
    return type(value) is int and 1 <= value <= 100


@dataclass
class FakeCloud:
    """Canned replies keyed by method and path, with per-test overrides."""

    switches: list[dict] = field(default_factory=switches)
    rooms: list[dict] = field(default_factory=rooms)
    hubs: list[dict] = field(default_factory=hubs)
    breakers: dict[str, list[dict]] = field(default_factory=breakers)
    cts: dict[str, list[dict]] = field(default_factory=cts)
    residences: list[dict] = field(
        default_factory=lambda: [
            {
                "id": RESIDENCE_ID,
                "name": "Home",
                "residentialAccountId": ACCOUNT_ID,
                "timezone": {"id": TIME_ZONE, "name": "Mountain Standard Time"},
                "energyCost": RATE,
                "billingDay": 1,
                "street": "1 Example Lane",
                "postcode": "00000",
                "geopoint": {"lat": 0.0, "lng": 0.0},
            }
        ]
    )
    permissions: list[dict] = field(
        default_factory=lambda: [
            {"id": 51, "residentialAccountId": ACCOUNT_ID, "access": "owner", "personId": USER_ID}
        ]
    )
    energy: dict[str, Any] = field(default_factory=dict)  # view name -> answer (status, body)
    login_replies: list[tuple[int, Any]] = field(default_factory=list)
    valid_tokens: set[str] = field(default_factory=lambda: {TOKEN, FRESH_TOKEN})
    accept_new_tokens: bool = True  # a token from a successful login is accepted
    refuse_token_for: set[str] = field(default_factory=set)  # paths holding these: 401
    overrides: dict[tuple[str, str], tuple[int, Any]] = field(default_factory=dict)
    sent: list[Sent] = field(default_factory=list)
    fail: Any = None  # an httpx2 exception class to raise instead of answering
    problems: list[str] = field(default_factory=list)  # unconfirmed or unexpected requests
    # Per switch ID, the answers to its next PATCHes in order: an HTTP status, an httpx2
    # exception class to raise, LOST (applied, but the answer never arrives), HANG,
    # CONNECT_HANG, or an ``Answered`` (applied, answered 200 with a chosen body). Once
    # used up, a PATCH is applied and answered 200 with the updated record.
    patch_replies: dict[int, list[Any]] = field(default_factory=dict)
    # Switches on which a brightness request leaves a switch that is off still off.
    level_leaves_off: set[int] = field(default_factory=set)
    # Per path, the answers to its next GETs in order: an HTTP status (answered with an
    # HTML page for 5xx), an httpx2 exception class to raise, or HANG. Once used up, the
    # GET is answered as usual.
    get_replies: dict[str, list[Any]] = field(default_factory=dict)
    # Whether to answer GET /IotSwitches/{id}: the research harness reads a device that
    # way; the server never may.
    switch_reads: bool = False
    # Whether one switch may get the same PATCH twice between reads of the switches: the
    # harness's restore may resend a saved value; a command never may.
    repeats_allowed: bool = False
    # Every request in order, for tests of ordering.
    timeline: Timeline = field(default_factory=lambda: Timeline())
    # The PATCHes since the last read of the switches: a command reads them fresh first.
    _patched: set[str] = field(default_factory=set)
    # Called with (switch ID, the fields the cloud changed) when a PATCH is applied: the
    # fake live connection sends the cloud's echo from here.
    on_accepted: list[Callable[[int, dict], None]] = field(default_factory=list)
    # Per circuit ID, the answers to its next PATCHes, as for switches, plus
    # ``AppliedThen(status)``. Once used up, a PATCH is applied and answered 200.
    circuit_patch_replies: dict[str, list[Any]] = field(default_factory=dict)
    # Per circuit ID, how the panel reports after an accepted PATCH (default: PanelReport()).
    panel_reports: dict[str, PanelReport] = field(default_factory=dict)
    # A circuit PATCH was received since the last read of the home's panel list.
    _circuit_patched: bool = False
    # Reports still to come: circuit ID -> (the field sent, the report, reads so far).
    _reporting: dict[str, tuple[str, PanelReport, int]] = field(default_factory=dict)

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle_async)

    async def handle_async(self, request: httpx2.Request) -> httpx2.Response:
        """As ``handle``, but a HANG reply never answers (until the caller gives up), and
        CONNECT_HANG behaves as a transport that cannot connect: it waits out every
        connect stage the request's own limits allow (the pool, then TCP, then TLS),
        then fails to connect."""
        response = self.handle(request)
        if response is HANG:
            await asyncio.Event().wait()
        if response is CONNECT_HANG:
            limits = request.extensions.get("timeout", {})
            await asyncio.sleep((limits.get("pool") or 0) + 2 * (limits.get("connect") or 0))
            raise httpx2.ConnectTimeout("canned connect timeout", request=request)
        return response

    def logins(self) -> list[Sent]:
        return [s for s in self.sent if s.method == "POST"]

    def reads(self) -> list[Sent]:
        return [s for s in self.sent if s.method == "GET"]

    def patches(self) -> list[tuple[int, Any]]:
        """(switch ID, body) of every switch PATCH received, in order."""
        return [
            (int(s.path.rsplit("/", 1)[1]), s.body)
            for s in self.sent
            if s.method == "PATCH" and "/IotSwitches/" in s.path
        ]

    def circuit_patches(self) -> list[tuple[str, Any]]:
        """(circuit ID, body) of every circuit PATCH received, in order."""
        return [
            (s.path.rsplit("/", 1)[1], s.body)
            for s in self.sent
            if s.method == "PATCH" and "/ResidentialBreakers/" in s.path
        ]

    def switch(self, switch_id: int) -> dict:
        return next(s for s in self.switches if s["id"] == switch_id)

    def circuit(self, circuit_id: str) -> dict:
        return next(b for records in self.breakers.values() for b in records
                    if b["id"] == circuit_id)  # fmt: skip

    def hub_of(self, circuit_id: str) -> dict:
        hub = next(h for h, records in self.breakers.items()
                   if any(b["id"] == circuit_id for b in records))  # fmt: skip
        return next(h for h in self.hubs if h["id"] == hub)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        """Answer one request. A problem is recorded as well as raised: the server turns
        the raised error into an ``[INTERNAL]`` tool result, and the ``cloud`` fixture
        fails the test on any recorded problem, so neither can be swallowed."""
        try:
            return self._handle(request)
        except AssertionError as problem:
            self.problems.append(str(problem))
            raise

    def _handle(self, request: httpx2.Request) -> httpx2.Response:
        if self.fail is not None:
            raise self.fail("canned failure", request=request)
        method, path = request.method, request.url.path
        body = json.loads(request.content) if request.content else None
        query = dict(request.url.params)
        self.sent.append(Sent(method, path, query, dict(request.headers), body))
        self.timeline.append((method, path) if body is None or method == "POST" else
                             (method, path, body))  # fmt: skip
        harness_read = self.switch_reads and bool(re.fullmatch(r"/api/IotSwitches/[0-9]+", path))
        if not is_confirmed(method, path) and not (method == "GET" and harness_read):
            raise AssertionError(f"request outside the confirmed list: {method} {path}")
        if request.url.host != "my.leviton.com" or request.url.scheme != "https":
            raise AssertionError(f"request to an unexpected host: {request.url.host}")
        if method == "GET" and path.endswith("/iotSwitches"):
            self._patched.clear()  # a command starts with this read
        if method == "GET" and path.endswith("/iotWhems"):
            self._circuit_patched = False  # a circuit command starts with this read
        if method == "GET" and self.get_replies.get(path):
            reply = self.get_replies[path].pop(0)
            if reply is HANG:
                return HANG
            if not isinstance(reply, int):
                raise reply("canned failure", request=request)
            if reply >= 500:
                return httpx2.Response(reply, html=BAD_GATEWAY_PAGE)
            return httpx2.Response(reply, json={"error": {"statusCode": reply}})
        if (method, path) in self.overrides:
            status, payload = self.overrides[(method, path)]
            return httpx2.Response(status, json=payload)
        if method == "POST":
            if not self.login_replies:
                raise AssertionError("unexpected login")
            reply = self.login_replies.pop(0)
            if reply is HANG:
                return HANG
            if not isinstance(reply, tuple):
                raise reply("canned failure", request=request)
            status, payload = reply
            if status == 200 and self.accept_new_tokens:
                self.valid_tokens.add(payload["id"])
            return httpx2.Response(status, json=payload)

        token = query.get("access_token") if "EnergyConsumption" in path else None
        token = token or request.headers.get("authorization")
        if method == "PATCH" and "/ResidentialBreakers/" in path:
            return self.patch_circuit(request, path.rsplit("/", 1)[1], query, body, token)
        if method == "PATCH":
            return self.patch(request, int(path.rsplit("/", 1)[1]), query, body, token)
        if token not in self.valid_tokens or any(p in path for p in self.refuse_token_for):
            return httpx2.Response(401, json=REJECTED)
        return self.answer(path, query)

    def patch(
        self, request: httpx2.Request, switch_id: int, query: dict, body: Any, token: Any
    ) -> httpx2.Response:
        if query or not is_confirmed_switch_body(body):
            raise AssertionError(f"unconfirmed switch PATCH: query {query}, body {body}")
        if request.headers.get("content-type") != "application/json":
            raise AssertionError("a switch PATCH without the JSON content type")
        sent = f"{switch_id} {json.dumps(body, sort_keys=True)}"
        if sent in self._patched and not self.repeats_allowed:
            raise AssertionError(f"the same PATCH twice in one command: {sent}")
        self._patched.add(sent)
        replies = self.patch_replies.get(switch_id, [])
        reply = replies.pop(0) if replies else 200
        if reply is HANG or reply is CONNECT_HANG:
            return reply
        if isinstance(reply, type) and issubclass(reply, Exception):
            raise reply("canned failure", request=request)
        if token not in self.valid_tokens:
            return httpx2.Response(401, json=REJECTED)
        if isinstance(reply, int) and reply != 200:
            return httpx2.Response(reply, json={"error": {"statusCode": reply}})
        record = self.switch(switch_id)
        changed = dict(body)
        if "brightness" in body and switch_id not in self.level_leaves_off:
            if record["power"] != "ON":
                changed["power"] = "ON"
            record["power"] = "ON"
        record.update(body)
        for hook in self.on_accepted:
            hook(switch_id, changed)
        if reply is LOST:
            raise httpx2.ReadTimeout("canned lost answer", request=request)
        if isinstance(reply, Answered):
            answer = reply.body(copy.deepcopy(record))
            if isinstance(answer, bytes):
                return httpx2.Response(200, content=answer)
            return httpx2.Response(200, json=answer)
        return ok(record)

    def patch_circuit(
        self, request: httpx2.Request, circuit_id: str, query: dict, body: Any, token: Any
    ) -> httpx2.Response:
        """One of the two confirmed circuit PATCHes, only to a circuit the app would offer
        the control for, and only once between reads of the home's panel list."""
        if query or not is_confirmed_circuit_body(body):
            raise AssertionError(f"unconfirmed circuit PATCH: query {query}, body {body}")
        if request.headers.get("content-type") != "application/json":
            raise AssertionError("a circuit PATCH without the JSON content type")
        try:
            record = self.circuit(circuit_id)
        except StopIteration:
            raise AssertionError("a circuit PATCH to an unknown circuit") from None
        ((sent_field, _),) = body.items()
        problems = {
            "is not metered": record["model"].startswith("NONE-"),
            "is not remote-capable": record.get("canRemoteOn") is not True,
            "is locked": record.get("locked") is True,
            "is on an offline panel": self.hub_of(circuit_id).get("connected") is not True,
            "is not on at its handle": record.get("currentState") != "ManualON",
            "is not in the state the request needs": (
                record.get("remoteState") != CIRCUIT_FIELDS[sent_field]
            ),
        }
        for problem, found in problems.items():
            if found:
                raise AssertionError(f"a circuit PATCH to a circuit that {problem}")
        if self._circuit_patched:
            raise AssertionError("a second circuit PATCH without a fresh read of the panels")
        self._circuit_patched = True
        replies = self.circuit_patch_replies.get(circuit_id, [])
        reply = replies.pop(0) if replies else 200
        if reply is HANG or reply is CONNECT_HANG:
            return reply
        if isinstance(reply, type) and issubclass(reply, Exception):
            raise reply("canned failure", request=request)
        if token not in self.valid_tokens:
            return httpx2.Response(401, json=REJECTED)
        if isinstance(reply, int) and reply != 200:
            return httpx2.Response(reply, json={"error": {"statusCode": reply}})
        record[sent_field] = True  # the request flag; the remote state waits for the panel
        report = self.panel_reports.get(circuit_id, PanelReport())
        self._reporting[circuit_id] = (sent_field, report, 0)
        if reply is LOST:
            raise httpx2.ReadTimeout("canned lost answer", request=request)
        if isinstance(reply, AppliedThen):
            return httpx2.Response(reply.status, json={"error": {"statusCode": reply.status}})
        if isinstance(reply, Answered):
            answer = reply.body(copy.deepcopy(record))
            if isinstance(answer, bytes):
                return httpx2.Response(200, content=answer)
            return httpx2.Response(200, json=answer)
        return ok(record)

    def _circuit_list(self, hub: str) -> list[dict]:
        """The panel's circuit list as it reads now: each pending report moves on by one
        read, and is applied on its read."""
        records = self.breakers.get(hub, [])
        missing = set()
        for circuit_id, (sent_field, report, reads) in list(self._reporting.items()):
            record = next((b for b in records if b["id"] == circuit_id), None)
            if record is None:
                continue
            reads += 1
            self._reporting[circuit_id] = (sent_field, report, reads)
            if report.missing:
                missing.add(circuit_id)
            if report.never:
                continue
            if reads < report.after:
                if report.pending:
                    record["remoteState"] = (
                        "RemotePENDINGOFF" if sent_field == "remoteTrip" else "RemotePENDINGON"
                    )
                continue
            record[sent_field] = False
            if report.handle is not None:
                record["currentState"] = report.handle
            if report.remote is not None:
                record["remoteState"] = report.remote
            elif report.handle is None:
                record["remoteState"] = "RemoteOFF" if sent_field == "remoteTrip" else "RemoteON"
            if not report.missing:
                del self._reporting[circuit_id]
        return [b for b in records if b["id"] not in missing]

    def answer(self, path: str, query: dict[str, str]) -> httpx2.Response:
        parts = path.removeprefix("/api/").split("/")
        if parts[0] == "Person":
            return ok(self.permissions)
        if parts[0] == "IotSwitches":  # the research harness's direct read
            return ok(self.switch(int(parts[1])))
        if parts[0] == "ResidentialAccounts":
            return ok([r for r in self.residences if str(r["residentialAccountId"]) == parts[1]])
        if parts[0] == "Residences" and parts[1].startswith("getAllEnergyConsumptionFor"):
            view = parts[1].removeprefix("getAllEnergyConsumptionFor")
            if view not in self.energy:
                raise AssertionError(f"no canned energy answer for {view}")
            status, payload = self.energy[view]
            return httpx2.Response(status, json=payload)
        if parts[0] == "Residences":
            listing = {
                "iotSwitches": self.switches,
                "residentialRooms": self.rooms,
                "iotWhems": self.hubs,
            }
            return ok(listing[parts[2]])
        if parts[0] == "IotWhems" and parts[2] == "residentialBreakers":
            return ok(self._circuit_list(parts[1]))
        if parts[0] == "IotWhems":
            return ok(self.cts.get(parts[1], []))
        raise AssertionError(f"no canned reply for {path}")


LOST = object()  # a PATCH the cloud applies but never answers
HANG = object()  # a request the cloud never answers, and does not apply
CONNECT_HANG = object()  # a request that cannot connect within its own limits
BAD_GATEWAY_PAGE = "<html><body><h1>502 Bad Gateway</h1></body></html>"


@dataclass(frozen=True)
class Answered:
    """A PATCH the cloud applies and answers 200, with the body *body* builds from the
    updated record: a JSON value, or bytes sent as they are."""

    body: Callable[[dict], Any]


NOT_JSON = Answered(lambda record: BAD_GATEWAY_PAGE.encode())
NO_POWER = Answered(lambda record: {k: v for k, v in record.items() if k != "power"})
OTHER_ID = Answered(lambda record: {**record, "id": record["id"] + 1000})
SHOWS_OFF = Answered(lambda record: {**record, "power": "OFF"})


class Timeline(list):
    """Every request in order. Tests can wait for a request, and hooks run as each one
    is added (to change the fakes mid-command)."""

    def __init__(self) -> None:
        super().__init__()
        self.hooks: list[Any] = []
        self._changed: asyncio.Event | None = None

    def append(self, item: Any) -> None:
        super().append(item)
        for hook in list(self.hooks):
            hook(item)
        if self._changed is not None:
            self._changed.set()

    async def reached(self, item: Any) -> None:
        while item not in self:
            self._changed = asyncio.Event()
            await self._changed.wait()


REJECTED = {"error": {"statusCode": 401, "code": "AUTHORIZATION_REQUIRED"}}


def is_confirmed(method: str, path: str) -> bool:
    return any(m == method and re.fullmatch(p, path) for m, p in ALLOWED)


def ok(payload: Any) -> httpx2.Response:
    return httpx2.Response(200, json=copy.deepcopy(payload))
