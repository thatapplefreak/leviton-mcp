"""Drive the real server in-process against the real cloud, on two named devices only,
or (circuit mode, below) on one named circuit only.

Run it only for a live check the owner has agreed to, on the devices or the circuit they
named.

usage (from the repo root):

  uv run python research/tools/server_live.py --out research/samples/<new folder> \
      --room <room> --light <light name> --fan <fan name> \
      [--light-room <room>] [--fan-room <room>] [--limit 12] [--max-minutes 10] \
      [--dry-run] '<calls>'

<calls> is a JSON list of [tool, {arguments}], for example
  '[["list_devices", {}], ["turn_off", {"device": "<light name>"}]]'.
A command tool may name only one of the two devices, with `device` (and optionally its
`room`); kind targets and `set_device_kind` are refused before anything is sent.

What it does:

1. Refuses to start, sending nothing, if <new folder> is not a new folder inside
   research/samples/ (git-ignored: the log holds real names and IDs), if a name does
   not match exactly one device in its room (exact, case kept), if the light is not a
   dimmable light by the server's kind rule without kind overrides (a light icon, or
   a generic icon such as "dimmer") or the fan is not a fan, or if either device's power and
   brightness cannot be read.
2. Saves both devices' original power and brightness in <new folder>/original.json.
3. Runs the calls through the server (built as ``leviton_mcp.server.main`` builds it,
   using a copy of the cached token; it cannot sign in). Before and after each call
   both devices are read directly (GET only). Everything goes to
   <new folder>/run.jsonl. A read answered 5xx, or that cannot reach the cloud, is
   retried with waits for up to 3 minutes; then the run stops. The calls stop too on
   Ctrl-C (SIGINT), on SIGTERM, and after --max-minutes (default 10).
4. Always restores both devices on every way out: the end of the calls, an error, a
   refused request, the limit, the time limit, SIGINT or SIGTERM. Each device on its
   own (a failure on one does not skip the other), with the single-field PATCH only:
   brightness first, then power, so a device that was off ends off. Reads and the
   restore itself are retried as in 3. A fresh read checks it; then, because the cloud
   may still apply a slow request, it waits 15 seconds, reads both again, and restores
   and checks once more any device that differs. Once the restore has begun, SIGINT
   and SIGTERM do not stop it: each prints a line saying the restore continues. The
   result is also written to <new folder>/restore.json.
   The cached token is copied into a private temporary folder (mode 0700, files 0600)
   only after SIGINT and SIGTERM handlers are installed. That folder is removed on
   every way out, including a signal during start-up. Leftover folders from a crashed
   earlier run are removed at the next start when no live process still holds them.

Its last lines are one per device: ``RESTORED <role>: <name>`` or
``NOT RESTORED <role>: <name>``. Exit status: 0 when every call ran and both were
restored; 2 when the run stopped early (or was interrupted) but both were restored;
1 when either was not restored, or it refused to start. A signal before the devices'
original state is saved just stops it: nothing has been sent by then.

Guards on every request the server sends: no method but GET and PATCH; a PATCH only to
the two resolved devices, only when the server's own fresh read in the same call
showed that device with that exact name, only with one confirmed single-field body
(a fan: brightness 25, 50, 75 or 100), and only while that device has had fewer than
``--limit`` command PATCHes in this run (default 12). The restore is not counted, so the
limit can never refuse it; it may send only the saved values to the two devices. Any
websocket is refused and logged (``ws-refused``). The token is never printed or
logged. ``--dry-run`` does everything but send PATCHes: the server's command requests
are refused as "could not connect", and the restore only reads.

Circuit mode (live check LC1 of issue #9; never run without the owner's agreement for
that circuit, at that time):

  uv run python research/tools/server_live.py --out research/samples/<new folder> \
      --circuit <circuit name> [--panel <panel name>] [--circuit-limit <n>] \
      [--max-minutes 10] [--dry-run] '<calls>'

LC1 is one run, on a circuit that is on at the start:

  '[["list_panels", {}], ["switch_off_circuit", {"circuit": "<name>"}],
    ["list_panels", {}], ["switch_off_circuit", {"circuit": "<name>"}],
    ["switch_on_circuit", {"circuit": "<name>"}], ["list_panels", {}]]'

- It refuses to start, sending nothing, unless <new folder> is new and inside
  research/samples/, every call is a read or switch_off_circuit / switch_on_circuit
  naming exactly that circuit (and that panel, when --panel is given) with no other
  argument, no direction is asked for three times in a row, and the brand's own read
  finds exactly one circuit of that exact name (case kept) that the panel offers for
  remote switching and whose state it can read. Device commands, set_device_kind and
  --light/--fan/--room are refused in this mode. Its state at the start is recorded.
- A circuit command in the same direction as the circuit command before it is a repeat
  (the second switch_off_circuit above): the circuit should already be in that state,
  so it must end not_sent, and any PATCH for it is refused.
- Guards on every request the server sends: no method but GET and PATCH; a PATCH only to
  that one circuit, only with ``{"remoteTrip": true}`` or ``{"remoteOn": true}`` (the
  JSON boolean true, nothing else), only after the server's own fresh read of that
  circuit's panel in the same call showed that exact name, never in the same direction
  as the PATCH before it, at most one per call, and at most ``--circuit-limit`` in the
  run (default: the number of circuit commands in the calls). Any other request is
  refused before the network, which the server sees as "could not connect". Any
  websocket is refused and logged.
- Before and after each call the circuit's panel list is read directly (GET only) and
  the circuit's record is logged to <new folder>/run.jsonl.
- The run stops at once, sending nothing more, after a circuit command whose outcome is
  neither ``reported`` nor ``not_sent`` (the panel did not report the asked state, the
  answer was missing or refused, or the tool failed), after a repeat that did not end
  not_sent, after any refused request, on Ctrl-C (SIGINT) or SIGTERM, and after
  --max-minutes.
- Nothing is sent to put the circuit back: switching it is the owner's call. After the
  calls, when any request went out, the circuit is read every 5 s for 30 s, so that a
  report the panel sends late is seen. The last line then compares it with the start:

    CIRCUIT <name>: as it started (<state>)
    CIRCUIT <name>: as it started (<state>); the run stopped early, check the log
    CIRCUIT <name>: NOT as it started: it was <state> and is now <state>. Switch it on
      (or off) from the brand's app, and confirm it at the panel.
    CIRCUIT <name>: state NOT known (it was <state> at the start). Check it in the
      brand's app and at the panel.

  A ``WARNING`` line comes before it when the circuit is left remotely off: its handle
  still shows on, and it must not be treated as safe to work on.
- ``--dry-run`` sends no PATCH (the server sees "could not connect"). The circuit then
  never changes, so a run with a repeat stops at the repeat, which would send.
- Exit status: 0 when every call ran and the circuit is as it started; 2 when the run
  stopped early and the circuit is as it started (check the log); 1 when it refused to
  start, or the circuit is not as it started, or its state is not known.
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import contextlib
import importlib
import json
import math
import os
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2
from fastmcp import Client

from leviton_mcp.circuit_states import state_record
from leviton_mcp.config import Settings
from leviton_mcp.leviton import connect
from leviton_mcp.leviton.adapter import Timings
from leviton_mcp.redact import install_log_scrubbing, register_secret
from leviton_mcp.server import build_server

LIMIT = 12
MAX_MINUTES = 10.0  # for the calls; the restore always runs after them
SETTLE = 15.0  # seconds to wait before checking the restored devices again
SAMPLES = Path(__file__).resolve().parents[2] / "research" / "samples"  # git-ignored
FAN_LEVELS = (25, 50, 75, 100)
BASE = "https://my.leviton.com/api"
TOKEN_FILE = Path.home() / ".local/state/leviton-mcp/token.json"
RETRY_FOR = 180.0  # seconds: how long a read or the restore keeps trying
RETRY_WAIT = 5.0
COMMANDS = {"turn_on", "turn_off", "set_brightness", "set_speed"}
READS = {"list_devices", "what_is_on", "list_panels", "usage", "current_draw"}
CIRCUIT_COMMANDS = {"switch_off_circuit", "switch_on_circuit"}
FIELD_DIRECTION = {"remoteTrip": "off", "remoteOn": "on"}  # the two circuit bodies' fields
CIRCUIT_SETTLE = 30.0  # seconds the circuit is read after the calls, for a late report
CIRCUIT_SETTLE_EVERY = 5.0
LIVE_TMP_PREFIX = "leviton-live-"
LIVE_TMP_PID = "pid"

_active_live_tmp: Path | None = None
_live_tmp_atexit_registered = False


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _discard_live_tmp(path: Path | None) -> None:
    if path is None:
        return
    shutil.rmtree(path, ignore_errors=True)


def _atexit_discard_live_tmp() -> None:
    global _active_live_tmp
    _discard_live_tmp(_active_live_tmp)
    _active_live_tmp = None


def sweep_stale_live_dirs(root: Path | None = None) -> None:
    """Remove leftover token copies from earlier crashed harness runs.

    Only a directory this user owns, named with the harness prefix, sitting directly
    in the temp folder, and not held by another live process, is removed. A leftover
    from this same process is removed too, unless it is the folder this run is using.
    """
    root = Path(tempfile.gettempdir() if root is None else root)
    try:
        entries = list(root.iterdir())
        root_resolved = root.resolve()
    except OSError:
        return
    active = None
    if _active_live_tmp is not None:
        with contextlib.suppress(OSError):
            active = _active_live_tmp.resolve()
    for entry in entries:
        if not entry.name.startswith(LIVE_TMP_PREFIX):
            continue
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
            info = entry.stat()
            if info.st_uid != os.getuid():
                continue
            resolved = entry.resolve()
            if resolved.parent != root_resolved:
                continue
            if active is not None and resolved == active:
                continue
        except OSError:
            continue
        pid_path = entry / LIVE_TMP_PID
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip()) if pid_path.is_file() else None
        except (OSError, ValueError):
            pid = None
        if pid is not None and pid != os.getpid() and _pid_is_alive(pid):
            continue
        _discard_live_tmp(entry)


def prepare_live_tmp() -> Path:
    """A private folder for this run's copy of the cached token."""
    global _active_live_tmp, _live_tmp_atexit_registered
    sweep_stale_live_dirs()
    tmp = Path(tempfile.mkdtemp(prefix=LIVE_TMP_PREFIX))
    os.chmod(tmp, 0o700)
    pid_path = tmp / LIVE_TMP_PID
    descriptor = os.open(pid_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(str(os.getpid()))
    _active_live_tmp = tmp
    if not _live_tmp_atexit_registered:
        atexit.register(_atexit_discard_live_tmp)
        _live_tmp_atexit_registered = True
    return tmp


def discard_live_tmp(tmp: Path | None) -> None:
    global _active_live_tmp
    _discard_live_tmp(tmp)
    if tmp is not None and _active_live_tmp == tmp:
        _active_live_tmp = None


def copy_token_private(source: Path, destination: Path) -> str:
    """Copy the cached login into *destination* as a mode 0600 file. Returns the token."""
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(destination.parent, 0o700)
    data = source.read_bytes()
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    os.chmod(destination, 0o600)
    token = json.loads(destination.read_text(encoding="utf-8"))["id"]
    if not isinstance(token, str) or not token:
        raise Stop("the cached token could not be read")
    install_log_scrubbing()
    register_secret(token)
    return token


def install_stop_handlers(
    loop: asyncio.AbstractEventLoop, handler: Callable[[signal.Signals], None]
) -> list[signal.Signals]:
    handled: list[signal.Signals] = []
    for number in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(number, handler, number)
        handled.append(number)
    return handled


def remove_stop_handlers(loop: asyncio.AbstractEventLoop, handled: list[signal.Signals]) -> None:
    for number in handled:
        loop.remove_signal_handler(number)


class Stop(Exception):
    """The run cannot go on (or start)."""


class Refused(httpx2.ConnectError):
    """Raised before anything is written: the server sees "could not connect"."""


@dataclass
class Target:
    role: str  # "light" or "fan"
    name: str
    room: str
    switch_id: str = ""
    power: str | None = None  # as found before anything was sent
    brightness: int | None = None

    @property
    def is_fan(self) -> bool:
        return self.role == "fan"


class Harness:
    def __init__(
        self,
        out: Path,
        targets: list[Target],
        *,
        limit: int = LIMIT,
        dry_run: bool = False,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        retry_for: float = RETRY_FOR,
        retry_wait: float = RETRY_WAIT,
        settle: float = SETTLE,
        echo: Callable[[str], None] = print,
    ) -> None:
        self.out = out
        self.targets = targets
        self.limit = limit
        self.dry_run = dry_run
        self.sleep, self.clock, self.echo = sleep, clock, echo
        self.retry_for, self.retry_wait = retry_for, retry_wait
        self.settle = settle
        self.stop_reason: str | None = None  # why the calls were cut short from outside
        self.counts: dict[str, int] = {}  # command PATCHes per device in this run
        self.names_seen: dict[str, Any] = {}  # from the server's own read in this call
        self.events: list[dict[str, Any]] = []
        self.refused: str | None = None  # why a request was refused, once one was

    def log(self, **record: Any) -> None:
        record["t"] = time.time()
        with (self.out / "run.jsonl").open("a") as f:
            f.write(json.dumps(record, default=str) + "\n")

    def target(self, switch_id: str) -> Target | None:
        return next((t for t in self.targets if t.switch_id and t.switch_id == switch_id), None)

    def new_call(self) -> None:
        self.names_seen = {}
        self.events = []

    def refuse(self, reason: str) -> None:
        self.refused = self.refused or reason
        self.log(kind="guard-refused", reason=reason)
        self.echo(f"   GUARD REFUSED: {reason}")

    def check_command(self, path: str, content: bytes) -> str:
        """A PATCH the server is about to send. Returns the switch ID; raises Refused."""
        prefix = "/api/IotSwitches/"
        switch_id = path.removeprefix(prefix)
        target = self.target(switch_id) if path.startswith(prefix) else None
        try:
            if target is None:
                raise Stop("a PATCH to a device that is not one of the two")
            if self.names_seen.get(switch_id) != target.name:
                raise Stop("a PATCH without a fresh read showing the expected name")
            body = json.loads(content)
            if not isinstance(body, dict) or len(body) != 1:
                raise Stop("a PATCH body that is not one field")
            ((field, value),) = body.items()
            ok = (field == "power" and value in ("ON", "OFF")) or (
                field == "brightness"
                and type(value) is int
                and (value in FAN_LEVELS if target.is_fan else 1 <= value <= 100)
            )
            if not ok:
                raise Stop(f"a PATCH body that is not allowed: {body}")
            if self.counts.get(switch_id, 0) >= self.limit:
                raise Stop(f"the {target.role}'s limit of {self.limit} PATCHes is reached")
        except (Stop, ValueError) as exc:
            self.refuse(str(exc))
            raise Refused(str(exc)) from None
        self.counts[switch_id] = self.counts.get(switch_id, 0) + 1
        return switch_id

    def check_restore(self, target: Target, body: dict[str, Any]) -> None:
        """The restore may send only a saved value to one of the two devices."""
        if target not in self.targets or not target.switch_id:
            raise Stop("a restore to a device that is not one of the two")
        if body not in ({"power": target.power}, {"brightness": target.brightness}):
            raise Stop("a restore body that is not a saved value")
        if target.power not in ("ON", "OFF") or not _brightness(target.brightness):
            raise Stop("no saved value to restore")

    async def retrying(
        self, what: str, attempt: Callable[[], Awaitable[httpx2.Response]]
    ) -> httpx2.Response:
        """*attempt* until it is answered below 500, waiting between tries, for up to
        ``retry_for`` seconds."""
        deadline = self.clock() + self.retry_for
        while True:
            try:
                response = await attempt()
                if response.status_code < 500:
                    return response
                problem = f"HTTP {response.status_code}"
            except httpx2.TransportError as exc:
                problem = type(exc).__name__
            if self.clock() + self.retry_wait > deadline:
                raise Stop(f"{what}: {problem}, still after {self.retry_for:.0f} s")
            self.echo(f"   {what}: {problem}; trying again in {self.retry_wait:.0f} s")
            self.log(kind="retry", what=what, problem=problem)
            await self.sleep(self.retry_wait)

    async def read(self, raw: httpx2.AsyncClient, token: str, target: Target) -> dict[str, Any]:
        """The device's record, read directly. Raises Stop if it cannot be read or no
        longer has the expected name."""
        response = await self.retrying(
            f"read {target.role}",
            lambda: raw.get(f"/IotSwitches/{target.switch_id}", headers={"Authorization": token}),
        )
        if response.status_code != 200:
            raise Stop(f"read {target.role}: HTTP {response.status_code}")
        try:
            record = response.json()
        except ValueError:
            raise Stop(f"read {target.role}: not JSON") from None
        if not isinstance(record, dict) or str(record.get("id")) != target.switch_id:
            raise Stop(f"read {target.role}: not the device's record")
        if record.get("name") != target.name:
            raise Stop(f"read {target.role}: it no longer has the expected name")
        return record

    async def restore_all(self, raw: httpx2.AsyncClient, token: str) -> dict[str, bool]:
        """Restore both devices, wait, then check both again and restore once more any
        that differs: the cloud may still apply a slow request after the first check."""
        for target in self.targets:
            await self.restore_one(raw, token, target)
        self.echo(f"   waiting {self.settle:.0f} s, then checking both devices again")
        await self.sleep(self.settle)
        restored = {}
        for target in self.targets:
            restored[target.role] = await self.restore_one(raw, token, target, again=True)
        return restored

    async def restore_one(
        self, raw: httpx2.AsyncClient, token: str, target: Target, *, again: bool = False
    ) -> bool:
        """Put one device back to its saved power and brightness, and check it."""
        try:
            record = await self.read(raw, token, target)
            if record.get("brightness") != target.brightness:
                await self._restore_patch(raw, token, target, {"brightness": target.brightness})
                record = await self.read(raw, token, target)
            if record.get("power") != target.power:
                await self._restore_patch(raw, token, target, {"power": target.power})
            record = await self.read(raw, token, target)
            restored = (record.get("power"), record.get("brightness")) == (
                target.power,
                target.brightness,
            )
            found = {"power": record.get("power"), "brightness": record.get("brightness")}
        except Exception as exc:  # anything: the other device must still be restored
            self.echo(f"   restore {target.role} failed: {exc}")
            restored, found = False, None
        self.log(kind="restore", role=target.role, again=again, restored=restored, found=found)
        return restored

    async def _restore_patch(
        self, raw: httpx2.AsyncClient, token: str, target: Target, body: dict[str, Any]
    ) -> None:
        self.check_restore(target, body)
        self.log(kind="restore-patch", role=target.role, body=body, dry_run=self.dry_run)
        if self.dry_run:
            return
        # Resending the same saved value is safe, so a restore that got no answer is
        # tried again, unlike a command.
        response = await self.retrying(
            f"restore {target.role}",
            lambda: raw.patch(
                f"/IotSwitches/{target.switch_id}", json=body, headers={"Authorization": token}
            ),
        )
        if response.status_code != 200:
            raise Stop(f"restore {target.role}: HTTP {response.status_code}")


def _brightness(value: Any) -> bool:
    return type(value) is int and 1 <= value <= 100


class GuardTransport(httpx2.AsyncBaseTransport):
    """Every request the server sends passes here first."""

    def __init__(self, harness: Harness, inner: httpx2.AsyncBaseTransport) -> None:
        self.h = harness
        self.inner = inner

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        method, path = request.method, request.url.path
        switch_id = None
        if method == "PATCH":
            switch_id = self.h.check_command(path, request.content)
            if self.h.dry_run:
                self.h.log(kind="dry-run", switch=switch_id, body=json.loads(request.content))
                self.h.echo(f"   DRY RUN: not sent {json.loads(request.content)}")
                raise Refused("dry run")
        elif method != "GET":
            self.h.refuse(f"{method} refused")
            raise Refused(f"{method} refused")
        started = time.time()
        response = await self.inner.handle_async_request(request)
        raw = await response.aread()
        answered = time.time()
        if method == "GET" and path.endswith("/iotSwitches") and response.status_code == 200:
            for record in json.loads(raw):
                self.h.names_seen[str(record.get("id"))] = record.get("name")
        event: dict[str, Any] = {
            "method": method,
            "status": response.status_code,
            "start": started,
            "end": answered,
        }
        if method == "PATCH":
            event.update(switch=switch_id, body=json.loads(request.content))
            self.h.log(kind="patch", **event)
        else:
            event["path"] = path.split("/")[2] if path.count("/") > 2 else path
        self.h.events.append(event)
        headers = [
            (k, v)
            for k, v in response.headers.items()
            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
        ]
        return httpx2.Response(response.status_code, headers=headers, content=raw, request=request)


def refuse_websockets(harness: Harness) -> None:
    """Make every way the websocket library opens a client connection fail and log."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        harness.log(kind="ws-refused")
        harness.echo("   WEBSOCKET REFUSED")
        raise RuntimeError("the server must not open a websocket")

    for name in ("websockets", "websockets.asyncio.client", "websockets.sync.client"):
        module = importlib.import_module(name)
        for function in ("connect", "unix_connect"):
            if hasattr(module, function):
                setattr(module, function, refuse)


def refuse_op(reference: str, token: str | None = None) -> str:
    raise RuntimeError("op must not be called")


def check_calls(calls: Any, targets: list[Target]) -> list[tuple[str, dict[str, Any]]]:
    """The calls, if every one is a read or a command naming one of the two devices."""
    if not isinstance(calls, list):
        raise Stop("the calls must be a JSON list")
    checked = []
    for call in calls:
        if not (isinstance(call, list) and len(call) == 2 and isinstance(call[1], dict)):
            raise Stop("each call must be [tool, {arguments}]")
        tool, arguments = call
        if tool in COMMANDS:
            target = next((t for t in targets if t.name == arguments.get("device")), None)
            if target is None or "kind" in arguments:
                raise Stop(f"{tool} must name one of the two devices with `device`")
            if arguments.get("room", target.room) != target.room:
                raise Stop(f"{tool} names another room")
            extra = set(arguments) - {"device", "room", "brightness", "speed"}
            if extra:
                raise Stop(f"{tool} has arguments that are not allowed: {sorted(extra)}")
        elif tool not in READS:
            raise Stop(f"{tool} is not allowed")
        checked.append((tool, arguments))
    return checked


async def resolve(brand: Any, harness: Harness, raw: httpx2.AsyncClient, token: str) -> None:
    """Find both devices by name and room, and save their original state."""
    home = await brand.read_home()
    for target in harness.targets:
        matches = [d for d in home.devices if d.name == target.name and d.room == target.room]
        if len(matches) != 1:
            raise Stop(f"{len(matches)} devices match the {target.role}'s name in its room")
        (device,) = matches
        if target.is_fan and (device.kind != "fan" or device.control != "fan_speeds"):
            raise Stop("the fan is not a fan")
        # device.kind is the server's own kind rule without kind overrides: a specific
        # light icon, or the default rule for a generic icon such as "dimmer".
        if not target.is_fan and (device.kind != "light" or device.control != "dimmer"):
            dimmable = "dimmable" if device.control == "dimmer" else "not dimmable"
            raise Stop(
                f"the light is not a dimmable light: its kind is {device.kind}, {dimmable}"
            )
        target.switch_id = device.key
    if harness.targets[0].switch_id == harness.targets[1].switch_id:
        raise Stop("the light and the fan are the same device")
    for target in harness.targets:
        record = await harness.read(raw, token, target)
        if record.get("power") not in ("ON", "OFF") or not _brightness(record.get("brightness")):
            raise Stop(f"the {target.role}'s power and brightness cannot be saved")
        target.power, target.brightness = record["power"], record["brightness"]
    original = {t.role: {"power": t.power, "brightness": t.brightness} for t in harness.targets}
    (harness.out / "original.json").write_text(json.dumps(original, indent=2))
    harness.log(kind="original", **original)


async def run(
    args: argparse.Namespace,
    *,
    inner: httpx2.AsyncBaseTransport | None = None,
    token_file: Path = TOKEN_FILE,
    timings: Timings | None = None,
    samples_dir: Path = SAMPLES,
    **harness_options: Any,
) -> int:
    """The whole run. Returns the exit status. *inner* replaces the network in tests."""
    if args.circuit is not None:
        return await run_circuit(
            args,
            inner=inner,
            token_file=token_file,
            timings=timings,
            samples_dir=samples_dir,
            **harness_options,
        )
    echo = harness_options.get("echo", print)
    targets = [
        Target("light", args.light, args.light_room or args.room),
        Target("fan", args.fan, args.fan_room or args.room),
    ]
    out = Path(args.out).resolve()
    try:
        calls = check_calls(json.loads(args.calls), targets)
        samples = samples_dir.resolve()
        if out == samples or not out.is_relative_to(samples):
            raise Stop(f"--out must be a new folder inside {samples_dir}")
        out.mkdir(parents=True, exist_ok=False)
    except (Stop, ValueError, FileExistsError) as exc:
        echo(f"NOT STARTED: {exc}")
        return 1
    harness = Harness(out, targets, limit=args.limit, dry_run=args.dry_run, **harness_options)
    refuse_websockets(harness)

    loop = asyncio.get_running_loop()
    handled: list[signal.Signals] = []
    tmp: Path | None = None
    brand: Any = None
    raw: httpx2.AsyncClient | None = None
    resolve_task: asyncio.Task[Any] | None = None
    calls_task: asyncio.Task[Any] | None = None
    restoring = False
    interrupted: signal.Signals | None = None
    restored: dict[str, bool] | None = None
    stopped = False

    def on_signal(number: signal.Signals) -> None:
        nonlocal interrupted
        interrupted = interrupted or number
        harness.log(kind="signal", signal=number.name, restoring=restoring)
        if restoring:
            echo(f"   {number.name} received: the restore is continuing, and ends with "
                 "RESTORED or NOT RESTORED for each device")  # fmt: skip
        elif calls_task is not None and not calls_task.done():
            if harness.stop_reason is None:
                harness.stop_reason = f"interrupted ({number.name})"
                calls_task.cancel()
            else:
                echo(f"   {number.name} received: already stopping; the restore follows")
        elif resolve_task is not None and not resolve_task.done():
            resolve_task.cancel()
        else:
            echo(f"   {number.name} received: already stopping")

    try:
        # Handlers first: a SIGTERM during start-up must still run the cleanup below.
        handled = install_stop_handlers(loop, on_signal)
        tmp = prepare_live_tmp()
        settings = Settings(config_dir=tmp / "config", state_dir=tmp / "state")
        token = copy_token_private(token_file, settings.token_path)

        network = inner or httpx2.AsyncHTTPTransport(trust_env=False)
        brand = connect(
            settings,
            transport=GuardTransport(harness, network),
            env={},
            op_reader=refuse_op,
            timings=timings,
        )
        raw = httpx2.AsyncClient(base_url=BASE, transport=network, trust_env=False, timeout=30)
        resolve_task = asyncio.create_task(resolve(brand, harness, raw, token))
        try:
            await resolve_task
        except asyncio.CancelledError:
            if interrupted is None:
                raise
            echo(f"STOPPED: interrupted ({interrupted.name})")
            return 2
        except Exception as exc:
            echo(f"NOT STARTED: {exc}")
            return 1
        # From here on something may be sent, so every way out goes through the restore.
        calls_task = asyncio.create_task(_calls(brand, settings, harness, raw, token, calls))
        try:
            await asyncio.wait({calls_task}, timeout=args.max_minutes * 60)
        except asyncio.CancelledError:  # the run itself was cancelled
            harness.stop_reason = harness.stop_reason or "interrupted"
        if not calls_task.done():
            harness.stop_reason = harness.stop_reason or (
                f"the time limit of {args.max_minutes:g} minutes was reached"
            )
            calls_task.cancel()
        stopped = await _settled(calls_task, echo)
        restoring = True
        restored = await _settled(asyncio.create_task(harness.restore_all(raw, token)), echo)
        with contextlib.suppress(OSError):  # the lines below are what must not be lost
            (out / "restore.json").write_text(
                json.dumps(
                    {
                        t.role: {
                            "restored": restored[t.role],
                            "original": {"power": t.power, "brightness": t.brightness},
                        }
                        for t in targets
                    },
                    indent=2,
                )
            )
    finally:
        if raw is not None:
            await raw.aclose()
        if brand is not None:
            await brand.close()
        discard_live_tmp(tmp)
        if restored is not None:
            if harness.stop_reason:
                stopped = True
            for target in targets:
                echo(f"{'RESTORED' if restored[target.role] else 'NOT RESTORED'} {target.role}: "
                     f"{target.name}")  # fmt: skip
        remove_stop_handlers(loop, handled)
    if restored is None:
        return 1
    if not all(restored.values()):
        return 1
    return 2 if stopped else 0


async def _settled(task: asyncio.Task[Any], echo: Callable[[str], None]) -> Any:
    """The task's result. A cancellation of the run while waiting does not reach the task:
    the wait goes on."""
    while True:
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():
                raise
            echo("   interrupted: waiting for the current step to finish")


async def _calls(
    brand: Any,
    settings: Settings,
    harness: Harness,
    raw: httpx2.AsyncClient,
    token: str,
    calls: list[tuple[str, dict[str, Any]]],
) -> bool:
    """Run the calls. Returns True if the run stopped before the end. Never raises,
    so the restore always follows; Ctrl-C arrives here as a cancellation."""
    pick = ("power", "brightness")
    try:
        async with Client(build_server(brand, settings)) as client:
            for tool, arguments in calls:
                harness.new_call()
                before = {t.role: await harness.read(raw, token, t) for t in harness.targets}
                started = time.time()
                result = await client.call_tool(tool, arguments, raise_on_error=False)
                took = time.time() - started
                events = list(harness.events)
                after = {t.role: await harness.read(raw, token, t) for t in harness.targets}
                payload = result.content[0].text if result.is_error else result.structured_content
                patches = [
                    {
                        "body": e["body"],
                        "status": e["status"],
                        "ms": round((e["end"] - e["start"]) * 1000),
                        "at": round(e["start"] - started, 2),
                        "role": harness.target(e["switch"]).role,  # type: ignore[union-attr]
                    }
                    for e in events
                    if e.get("method") == "PATCH"
                ]
                harness.log(
                    kind="call",
                    tool=tool,
                    arguments=arguments,
                    seconds=round(took, 2),
                    is_error=result.is_error,
                    result=payload,
                    patches=patches,
                    before={r: {k: v.get(k) for k in pick} for r, v in before.items()},
                    after={r: {k: v.get(k) for k in pick} for r, v in after.items()},
                    events=events,
                )
                harness.echo(f"== {tool} {json.dumps(arguments)}  {took:.2f}s  "
                             f"error={result.is_error}")  # fmt: skip
                harness.echo(f"   result: {json.dumps(payload)[:1500]}")
                harness.echo(f"   patches: {json.dumps(patches)}")
                for role in before:
                    b, a = before[role], after[role]
                    harness.echo(f"   {role}: {b['power']}/{b['brightness']} -> "
                                 f"{a['power']}/{a['brightness']}")  # fmt: skip
                if harness.refused:
                    raise Stop(f"a request was refused: {harness.refused}")
    except asyncio.CancelledError:
        reason = harness.stop_reason or "interrupted"
        harness.echo(f"STOPPED: {reason}")
        harness.log(kind="stopped", reason=reason)
        return True
    except Exception as exc:
        harness.echo(f"STOPPED: {exc}")
        harness.log(kind="stopped", reason=str(exc))
        return True
    return False


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Drive the server against two real devices, or one real circuit."
    )
    parser.add_argument("--out", required=True, help="a new folder in research/samples/")
    parser.add_argument("--room", help="the devices' room (device mode)")
    parser.add_argument("--light", help="the light's exact name (device mode)")
    parser.add_argument("--fan", help="the fan's exact name (device mode)")
    parser.add_argument("--light-room", help="the light's room, if not --room")
    parser.add_argument("--fan-room", help="the fan's room, if not --room")
    parser.add_argument("--limit", type=int, default=LIMIT, help="command PATCHes per device")
    parser.add_argument("--circuit", help="circuit mode: the circuit's exact name")
    parser.add_argument("--panel", help="circuit mode: the circuit's panel, exact name")
    parser.add_argument(
        "--circuit-limit",
        type=int,
        default=None,
        help="circuit mode: circuit PATCHes in the run (default: the circuit commands listed)",
    )
    parser.add_argument(
        "--max-minutes", type=float, default=MAX_MINUTES, help="time for the calls"
    )
    parser.add_argument("--dry-run", action="store_true", help="send no PATCH at all")
    parser.add_argument("calls", help="JSON list of [tool, {arguments}]")
    args = parser.parse_args(argv)
    if args.circuit is None:
        if not (args.room and args.light and args.fan):
            parser.error("device mode needs --room, --light and --fan")
        if args.panel is not None:
            parser.error("--panel is for circuit mode (--circuit)")
    elif any(
        getattr(args, name) is not None
        for name in ("room", "light", "fan", "light_room", "fan_room")
    ):
        parser.error("circuit mode (--circuit) takes no device options")
    return args


# --- circuit mode ------------------------------------------------------------------------


@dataclass(frozen=True)
class CircuitCall:
    tool: str
    arguments: dict[str, Any]
    # The same direction as the circuit command before it: the circuit should already be
    # in that state, so it must send nothing (outcome not_sent).
    repeat: bool = False


class CircuitHarness:
    """The guards and the log of a circuit-mode run, on one named circuit."""

    def __init__(
        self,
        out: Path,
        name: str,
        panel: str | None,
        *,
        limit: int,
        dry_run: bool = False,
        echo: Callable[[str], None] = print,
    ) -> None:
        self.out = out
        self.name, self.panel = name, panel
        self.limit = limit
        self.dry_run = dry_run
        self.echo = echo
        self.key = ""  # the circuit's id, once found
        self.hub = ""  # its panel's id
        self.sent = 0  # circuit PATCHes passed on in this run
        self.sent_in_call = 0
        self.last_direction: str | None = None  # of the last PATCH passed on
        self.expect_nothing_sent = False  # the current call is a repeat
        self.names_seen: dict[str, Any] = {}  # from the server's own read in this call
        self.events: list[dict[str, Any]] = []
        self.refused: str | None = None
        self.stop_reason: str | None = None

    def log(self, **record: Any) -> None:
        record["t"] = time.time()
        with (self.out / "run.jsonl").open("a") as f:
            f.write(json.dumps(record, default=str) + "\n")

    def new_call(self, call: CircuitCall | None = None) -> None:
        self.names_seen = {}
        self.events = []
        self.sent_in_call = 0
        self.expect_nothing_sent = call is not None and call.repeat

    def refuse(self, reason: str) -> None:
        self.refused = self.refused or reason
        self.log(kind="guard-refused", reason=reason)
        self.echo(f"   GUARD REFUSED: {reason}")

    def check_method(self, method: str) -> None:
        """Only GET and PATCH ever pass. Raises Refused."""
        if method not in ("GET", "PATCH"):
            self.refuse(f"{method} refused")
            raise Refused(f"{method} refused")

    def check_command(self, path: str, content: bytes) -> dict[str, Any]:
        """A PATCH the server is about to send. Returns its body; raises Refused."""
        try:
            if not self.key or path != f"/api/ResidentialBreakers/{self.key}":
                raise Stop("a PATCH to anything but the one circuit")
            if self.names_seen.get(self.key) != self.name:
                raise Stop("a PATCH without a fresh read showing the expected name")
            body = json.loads(content)
            if not (
                isinstance(body, dict)
                and len(body) == 1
                and next(iter(body)) in FIELD_DIRECTION
                and next(iter(body.values())) is True
            ):
                raise Stop(f"a PATCH body that is not allowed: {body}")
            direction = FIELD_DIRECTION[next(iter(body))]
            if self.expect_nothing_sent:
                raise Stop("a PATCH for a call expected to send nothing")
            if direction == self.last_direction:
                raise Stop(f"a second switch-{direction} PATCH in a row")
            if self.sent_in_call >= 1:
                raise Stop("a second circuit PATCH in one call")
            if self.sent >= self.limit:
                raise Stop(f"the circuit's limit of {self.limit} PATCHes is reached")
        except (Stop, ValueError) as exc:
            self.refuse(str(exc))
            raise Refused(str(exc)) from None
        self.sent += 1
        self.sent_in_call += 1
        self.last_direction = direction
        return body

    async def read(self, raw: httpx2.AsyncClient, token: str) -> dict[str, Any]:
        """The circuit's record, from its panel's list, read directly. Raises Stop."""
        response = await raw.get(
            f"/IotWhems/{self.hub}/residentialBreakers", headers={"Authorization": token}
        )
        if response.status_code != 200:
            raise Stop(f"read circuit: HTTP {response.status_code}")
        try:
            records = response.json()
        except ValueError:
            raise Stop("read circuit: not JSON") from None
        record = next(
            (r for r in records if isinstance(r, dict) and r.get("id") == self.key), None
        )
        if record is None or record.get("name") != self.name:
            raise Stop("read circuit: not found with the expected name")
        return record


class CircuitGuardTransport(httpx2.AsyncBaseTransport):
    """Every request the server, or the harness's own reads through the brand, send in
    circuit mode passes here first."""

    def __init__(self, harness: CircuitHarness, inner: httpx2.AsyncBaseTransport) -> None:
        self.h = harness
        self.inner = inner

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        method, path = request.method, request.url.path
        self.h.check_method(method)
        body = None
        if method == "PATCH":
            body = self.h.check_command(path, request.content)
            if self.h.dry_run:
                self.h.log(kind="dry-run", body=body)
                self.h.echo(f"   DRY RUN: not sent {body}")
                raise Refused("dry run")
        started = time.time()
        response = await self.inner.handle_async_request(request)
        raw = await response.aread()
        answered = time.time()
        if (
            method == "GET"
            and path == f"/api/IotWhems/{self.h.hub}/residentialBreakers"
            and response.status_code == 200
        ):
            for record in json.loads(raw):
                if isinstance(record, dict) and record.get("id") == self.h.key:
                    self.h.names_seen[self.h.key] = record.get("name")
        event: dict[str, Any] = {
            "method": method,
            "status": response.status_code,
            "start": started,
            "end": answered,
        }
        if method == "PATCH":
            event["body"] = body
            self.h.log(kind="patch", **event)
        else:
            event["path"] = path.split("/")[-1]
        self.h.events.append(event)
        headers = [
            (k, v)
            for k, v in response.headers.items()
            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
        ]
        return httpx2.Response(response.status_code, headers=headers, content=raw, request=request)


def check_circuit_calls(calls: Any, name: str, panel: str | None) -> list[CircuitCall]:
    """The calls, if every one is a read or a circuit command naming exactly the circuit,
    and no direction is asked for three times in a row. A circuit command in the same
    direction as the one before it is a repeat: it must send nothing."""
    if not isinstance(calls, list):
        raise Stop("the calls must be a JSON list")
    wanted = {"circuit": name} if panel is None else {"circuit": name, "panel": panel}
    checked: list[CircuitCall] = []
    previous: CircuitCall | None = None  # the last circuit command
    for call in calls:
        if not (isinstance(call, list) and len(call) == 2 and isinstance(call[1], dict)):
            raise Stop("each call must be [tool, {arguments}]")
        tool, arguments = call
        if tool in CIRCUIT_COMMANDS:
            if arguments != wanted:
                raise Stop(f"{tool} must name exactly the circuit, and nothing else")
            repeat = previous is not None and previous.tool == tool
            if repeat and previous is not None and previous.repeat:
                raise Stop(f"{tool} three times in a row")
            checked.append(CircuitCall(tool, arguments, repeat))
            previous = checked[-1]
        elif tool in READS:
            checked.append(CircuitCall(tool, arguments))
        else:
            raise Stop(f"{tool} is not allowed in circuit mode")
    return checked


def _circuit_fields(record: dict[str, Any]) -> dict[str, Any]:
    keep = ("currentState", "remoteState", "remoteTrip", "remoteOn", "locked", "power", "power2")
    return {k: record.get(k) for k in keep}


async def resolve_circuit(brand: Any, harness: CircuitHarness) -> str:
    """Find the one circuit by its exact name (and panel) with the brand's own panels read,
    and return its state."""
    panels = await brand.read_panels()
    matches = [
        (p, c)
        for p in panels.panels
        if harness.panel is None or p.name == harness.panel
        for c in p.circuits
        if c.name == harness.name
    ]
    if len(matches) != 1:
        raise Stop(f"{len(matches)} circuits match the name (exactly, case kept)")
    ((panel, circuit),) = matches
    if not circuit.metered or not circuit.remote_capable or circuit.switching_key is None:
        raise Stop("the panel does not offer that circuit for remote switching")
    if circuit.state is None:
        raise Stop("the circuit's state cannot be read")
    harness.key, harness.hub = circuit.switching_key, panel.key
    harness.log(kind="start", position=circuit.position, poles=circuit.poles,
                state=state_record(circuit), panel_online=panel.online)  # fmt: skip
    return circuit.state


async def read_circuit_state(brand: Any, harness: CircuitHarness) -> str | None:
    """The circuit's state now, with the brand's own panels read; None when not found."""
    panels = await brand.read_panels()
    found = next(
        (c for p in panels.panels if p.key == harness.hub for c in p.circuits
         if c.switching_key == harness.key and c.name == harness.name),
        None,
    )  # fmt: skip
    return found.state if found is not None else None


async def settle_circuit(
    brand: Any,
    harness: CircuitHarness,
    sleep: Callable[[float], Awaitable[Any]],
    settle: float,
    every: float,
) -> str | None:
    """The circuit's state at the end. When a request went out in this run, it is read
    every *every* seconds for *settle* seconds first, so that a report the panel sends
    late is seen; the last read counts."""
    waits = math.ceil(settle / every) if harness.sent and not harness.dry_run else 0
    if waits:
        harness.echo(f"   reading the circuit for {settle:g} s, for a late report")
    state: str | None = None
    for attempt in range(waits + 1):
        if attempt:
            await sleep(every)
        try:
            state = await read_circuit_state(brand, harness)
        except Exception as exc:  # a failed read: the state is not known
            harness.echo(f"   reading the circuit failed: {exc}")
            state = None
        harness.log(kind="settle-read", state=state)
    return state


ACTIONS = {
    ("on", "remotely_off"): "Switch it on from the brand's app",
    ("remotely_off", "on"): "Switch it off from the brand's app",
}


def circuit_ending(
    name: str, start: str, final: str | None, stopped: bool, echo: Callable[[str], None]
) -> int:
    """Print the last lines, and return the exit status."""
    if final is None:
        echo(f"CIRCUIT {name}: state NOT known (it was {start} at the start). Check it in "
             "the brand's app and at the panel.")  # fmt: skip
        return 1
    if final == start:
        early = "; the run stopped early, check the log" if stopped else ""
        echo(f"CIRCUIT {name}: as it started ({final}){early}")
        return 2 if stopped else 0
    if final == "remotely_off":
        echo("WARNING: the circuit is remotely off. Its handle still shows on: it must not "
             "be treated as safe to work on.")  # fmt: skip
    action = ACTIONS.get((start, final), "Check it in the brand's app")
    echo(f"CIRCUIT {name}: NOT as it started: it was {start} and is now {final}. {action}, "
         "and confirm it at the panel.")  # fmt: skip
    return 1


async def run_circuit(
    args: argparse.Namespace,
    *,
    inner: httpx2.AsyncBaseTransport | None = None,
    token_file: Path = TOKEN_FILE,
    timings: Timings | None = None,
    samples_dir: Path = SAMPLES,
    echo: Callable[[str], None] = print,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    settle: float = CIRCUIT_SETTLE,
    settle_every: float = CIRCUIT_SETTLE_EVERY,
    **_: Any,
) -> int:
    """Circuit mode. Returns the exit status: 0 every call ran and the circuit is as it
    started; 2 the run stopped early and the circuit is as it started; 1 it refused to
    start, or the circuit is not as it started, or its state is not known."""
    out = Path(args.out).resolve()
    try:
        calls = check_circuit_calls(json.loads(args.calls), args.circuit, args.panel)
        samples = samples_dir.resolve()
        if out == samples or not out.is_relative_to(samples):
            raise Stop(f"--out must be a new folder inside {samples_dir}")
        out.mkdir(parents=True, exist_ok=False)
    except (Stop, ValueError, FileExistsError) as exc:
        echo(f"NOT STARTED: {exc}")
        return 1
    limit = args.circuit_limit
    if limit is None:  # one PATCH at most for each circuit command in the list
        limit = sum(1 for c in calls if c.tool in CIRCUIT_COMMANDS)
    harness = CircuitHarness(
        out, args.circuit, args.panel, limit=limit, dry_run=args.dry_run, echo=echo
    )
    refuse_websockets(harness)  # type: ignore[arg-type]

    loop = asyncio.get_running_loop()
    handled: list[signal.Signals] = []
    tmp: Path | None = None
    server_brand: Any = None
    reader: Any = None
    raw: httpx2.AsyncClient | None = None
    resolve_task: asyncio.Task[Any] | None = None
    calls_task: asyncio.Task[Any] | None = None
    interrupted: signal.Signals | None = None
    start: str | None = None
    final: str | None = None
    stopped = False

    def on_signal(number: signal.Signals) -> None:
        nonlocal interrupted
        interrupted = interrupted or number
        harness.log(kind="signal", signal=number.name)
        if calls_task is not None and not calls_task.done():
            if harness.stop_reason is None:
                harness.stop_reason = f"interrupted ({number.name})"
                calls_task.cancel()
        elif resolve_task is not None and not resolve_task.done():
            resolve_task.cancel()

    try:
        handled = install_stop_handlers(loop, on_signal)
        tmp = prepare_live_tmp()
        settings = Settings(config_dir=tmp / "config", state_dir=tmp / "state")
        token = copy_token_private(token_file, settings.token_path)

        network = inner or httpx2.AsyncHTTPTransport(trust_env=False)

        def brand() -> Any:
            return connect(
                settings,
                transport=CircuitGuardTransport(harness, network),
                env={},
                op_reader=refuse_op,
                timings=timings,
            )

        server_brand = brand()
        reader = brand()  # the harness's own reads: the server closes its brand when it stops
        raw = httpx2.AsyncClient(base_url=BASE, transport=network, trust_env=False, timeout=30)
        resolve_task = asyncio.create_task(resolve_circuit(reader, harness))
        try:
            start = await resolve_task
        except asyncio.CancelledError:
            if interrupted is None:
                raise
            echo(f"STOPPED: interrupted ({interrupted.name})")
            return 2
        except Exception as exc:
            echo(f"NOT STARTED: {exc}")
            return 1
        echo(f"   the circuit is {start} at the start")
        calls_task = asyncio.create_task(
            _circuit_calls(server_brand, settings, harness, raw, token, calls)
        )
        await asyncio.wait({calls_task}, timeout=args.max_minutes * 60)
        if not calls_task.done():
            harness.stop_reason = harness.stop_reason or (
                f"the time limit of {args.max_minutes:g} minutes was reached"
            )
            calls_task.cancel()
        stopped = await _settled(calls_task, echo) or harness.stop_reason is not None
        final = await settle_circuit(reader, harness, sleep, settle, settle_every)
        harness.log(kind="final", start=start, state=final, stopped=stopped)
    finally:
        if raw is not None:
            await raw.aclose()
        if reader is not None:
            await reader.close()
        if server_brand is not None:
            await server_brand.close()
        discard_live_tmp(tmp)
        remove_stop_handlers(loop, handled)
    if start is None:
        return 1
    return circuit_ending(args.circuit, start, final, stopped, echo)


async def _circuit_calls(
    brand: Any,
    settings: Settings,
    harness: CircuitHarness,
    raw: httpx2.AsyncClient,
    token: str,
    calls: list[CircuitCall],
) -> bool:
    """Run the calls. Returns True if the run stopped before the end. Never raises.

    The run stops at once after a circuit command whose outcome is neither ``reported``
    (the panel reported the asked state) nor ``not_sent``, after a repeat that sent
    anything, and after any refused request: the circuit's state is then not what the
    next call expects."""
    try:
        async with Client(build_server(brand, settings)) as client:
            for call in calls:
                tool, arguments = call.tool, call.arguments
                harness.new_call(call)
                before = _circuit_fields(await harness.read(raw, token))
                started = time.time()
                result = await client.call_tool(tool, arguments, raise_on_error=False)
                took = time.time() - started
                events = list(harness.events)
                after = _circuit_fields(await harness.read(raw, token))
                payload = result.content[0].text if result.is_error else result.structured_content
                patches = [
                    {
                        "body": e["body"],
                        "status": e["status"],
                        "ms": round((e["end"] - e["start"]) * 1000),
                        "at": round(e["start"] - started, 2),
                    }
                    for e in events
                    if e.get("method") == "PATCH"
                ]
                harness.log(kind="call", tool=tool, arguments=arguments, seconds=round(took, 2),
                            is_error=result.is_error, result=payload, patches=patches,
                            before=before, after=after, events=events)  # fmt: skip
                harness.echo(f"== {tool} {json.dumps(arguments)}  {took:.2f}s  "
                             f"error={result.is_error}")  # fmt: skip
                harness.echo(f"   result: {json.dumps(payload)[:1500]}")
                harness.echo(f"   patches: {json.dumps(patches)}")
                harness.echo(f"   circuit: {json.dumps(before)} -> {json.dumps(after)}")
                if harness.refused:
                    raise Stop(f"a request was refused: {harness.refused}")
                if tool in CIRCUIT_COMMANDS:
                    outcome = None if result.is_error else payload.get("outcome")
                    reason = None if result.is_error else payload.get("reason")
                    if call.repeat and outcome != "not_sent":
                        raise Stop(f"{tool} repeated, and it did not end not_sent: check the "
                                   "circuit")  # fmt: skip
                    if outcome not in ("reported", "not_sent"):
                        ended = "an error" if result.is_error else f"{outcome} ({reason})"
                        raise Stop(f"{tool} ended {ended}: check the circuit")
    except asyncio.CancelledError:
        reason = harness.stop_reason or "interrupted"
        harness.echo(f"STOPPED: {reason}")
        harness.log(kind="stopped", reason=reason)
        return True
    except Exception as exc:
        harness.echo(f"STOPPED: {exc}")
        harness.log(kind="stopped", reason=str(exc))
        return True
    return False


if __name__ == "__main__":
    sys.exit(asyncio.run(run(parse(sys.argv[1:]))))
