"""Drive the real server in-process against the real cloud, for two named switches only.

The server is built exactly as ``leviton_mcp.server.main`` builds it (real ``connect``,
real timings, FastMCP's in-memory client as in the tests), with three things changed:

- it uses a copy of the cached session in a temporary state directory, and cannot sign
  in (no environment, no secrets file, ``op`` refused), so a rejected token stops it
  without touching the real cache;
- every HTTP request goes through a guard: no POST at all, GETs pass, and a PATCH is
  sent only to one of the two switches named on the command line, only when the
  server's own fresh read in the same tool call showed that switch with that exact name,
  only with one confirmed single-field body (fan: 25/50/75/100), and only while that
  switch has had fewer than 40 PATCHes in total (counted in <out>/counts.json, shared
  with confirm_test.mjs);
- the server opens no websocket; any attempt to open one is refused and logged
  (``ws-refused``), so the log shows that none was opened.

usage (from the repo root):
  uv run python research/tools/server_live.py <outDir> L:<id>=<name> F:<id>=<name> '<json calls>'
where calls is a list of [tool, {arguments}]. Before and after each call both switches'
REST records are read directly (GET only) and logged with the tool's result and timing.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx2
from fastmcp import Client

from leviton_mcp.config import Settings
from leviton_mcp.leviton import connect
from leviton_mcp.server import build_server

MAX_PER_DEVICE = 40
FAN_LEVELS = (25, 50, 75, 100)
BASE = "https://my.leviton.com/api"


class Refused(httpx2.ConnectError):
    """Raised before anything is written: the server sees "could not connect"."""


class Harness:
    def __init__(self, out: Path, devices: dict[str, tuple[str, bool]]) -> None:
        self.out = out
        self.devices = devices  # id -> (name, is_fan)
        self.counts_path = out / "counts.json"
        self.log_path = out / f"server-{time.strftime('%Y%m%dT%H%M%S')}.jsonl"
        self.names_seen: dict[str, str] = {}  # from the server's own read in this call
        self.events: list[dict[str, Any]] = []

    def log(self, **record: Any) -> None:
        record["t"] = time.time()
        with self.log_path.open("a") as f:
            f.write(json.dumps(record, default=str) + "\n")

    def new_call(self) -> None:
        self.names_seen = {}
        self.events = []

    def _bump(self, switch_id: str) -> None:
        counts = json.loads(self.counts_path.read_text()) if self.counts_path.exists() else {}
        n = counts.get(switch_id, 0) + 1
        if n > MAX_PER_DEVICE:
            raise RuntimeError(f"cap reached for {switch_id}")
        counts[switch_id] = n
        self.counts_path.write_text(json.dumps(counts))

    def check_patch(self, path: str, content: bytes) -> str:
        prefix = "/api/IotSwitches/"
        switch_id = path.removeprefix(prefix)
        if not path.startswith(prefix) or switch_id not in self.devices:
            raise RuntimeError("PATCH to a switch that is not allowed")
        name, is_fan = self.devices[switch_id]
        if self.names_seen.get(switch_id) != name:
            raise RuntimeError("PATCH without a fresh read showing the expected name")
        body = json.loads(content)
        if not isinstance(body, dict) or len(body) != 1:
            raise RuntimeError("PATCH body is not one field")
        ((field, value),) = body.items()
        ok = (field == "power" and value in ("ON", "OFF")) or (
            field == "brightness"
            and type(value) is int
            and (value in FAN_LEVELS if is_fan else 1 <= value <= 100)
        )
        if not ok:
            raise RuntimeError(f"PATCH body refused: {body}")
        self._bump(switch_id)
        return switch_id


class GuardTransport(httpx2.AsyncBaseTransport):
    def __init__(self, harness: Harness) -> None:
        self.h = harness
        self.inner = httpx2.AsyncHTTPTransport(trust_env=False)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        method, path = request.method, request.url.path
        switch_id = None
        try:
            if method == "PATCH":
                switch_id = self.h.check_patch(path, request.content)
            elif method != "GET":
                raise RuntimeError(f"{method} refused")
        except Exception as exc:
            self.h.log(kind="guard-refused", method=method, reason=str(exc))
            print("   GUARD REFUSED", method, exc)
            raise Refused(str(exc), request=request) from None
        started = time.time()
        response = await self.inner.handle_async_request(request)
        raw = await response.aread()
        answered = time.time()
        if method == "GET" and path.endswith("/iotSwitches") and response.status_code == 200:
            for record in json.loads(raw):
                self.h.names_seen[str(record.get("id"))] = record.get("name")
        event = {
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
        print("   WEBSOCKET REFUSED")
        raise RuntimeError("the server must not open a websocket")

    for name in ("websockets", "websockets.asyncio.client", "websockets.sync.client"):
        module = importlib.import_module(name)
        for function in ("connect", "unix_connect"):
            if hasattr(module, function):
                setattr(module, function, refuse)


def refuse_op(reference: str, token: str | None = None) -> str:
    raise RuntimeError("op must not be called")


async def read_raw(raw: httpx2.AsyncClient, token: str, switch_id: str) -> dict[str, Any]:
    for _ in range(4):  # a passing 5xx from the cloud is retried; a GET changes nothing
        r = await raw.get(f"{BASE}/IotSwitches/{switch_id}", headers={"Authorization": token})
        if r.status_code < 500:
            break
        await asyncio.sleep(2)
    if r.status_code != 200:
        raise RuntimeError(f"raw GET answered {r.status_code}: stopping")
    return r.json()


async def main(out: Path, specs: list[str], calls: list[list[Any]]) -> None:
    devices: dict[str, tuple[str, bool]] = {}
    for spec in specs:
        role, _, rest = spec.partition(":")
        switch_id, _, name = rest.partition("=")
        devices[switch_id] = (name, role == "F")
    harness = Harness(out, devices)

    tmp = Path(tempfile.mkdtemp(prefix="leviton-live-"))
    os.chmod(tmp, 0o700)
    settings = Settings(config_dir=tmp / "config", state_dir=tmp / "state")
    settings.state_dir.mkdir(mode=0o700, parents=True)
    real_token = Path.home() / ".local/state/leviton-mcp/token.json"
    shutil.copyfile(real_token, settings.token_path)
    os.chmod(settings.token_path, 0o600)
    token = json.loads(settings.token_path.read_text())["id"]
    refuse_websockets(harness)

    brand = connect(
        settings,
        transport=GuardTransport(harness),
        env={},
        op_reader=refuse_op,
    )
    server = build_server(brand, settings)
    pick = ("power", "brightness", "lastUpdated", "rssi")
    try:
        async with Client(server) as client, httpx2.AsyncClient(trust_env=False) as raw:
            for tool, arguments in calls:
                harness.new_call()
                before = {i: await read_raw(raw, token, i) for i in devices}
                for i, record in before.items():
                    if record.get("name") != devices[i][0]:
                        raise RuntimeError(f"{i} no longer has the expected name: stopping")
                started = time.time()
                result = await client.call_tool(tool, arguments, raise_on_error=False)
                took = time.time() - started
                events = list(harness.events)
                after = {i: await read_raw(raw, token, i) for i in devices}
                payload = result.content[0].text if result.is_error else result.structured_content
                patches = [
                    {
                        "body": e["body"],
                        "status": e["status"],
                        "ms": round((e["end"] - e["start"]) * 1000),
                        "at": round(e["start"] - started, 2),
                        "switch": e["switch"],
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
                    before={i: {k: r.get(k) for k in pick} for i, r in before.items()},
                    after={i: {k: r.get(k) for k in pick} for i, r in after.items()},
                    events=events,
                )
                print(f"== {tool} {json.dumps(arguments)}  {took:.2f}s  error={result.is_error}")
                print("   result:", json.dumps(payload)[:1500])
                print("   patches:", json.dumps(patches))
                for i in devices:
                    b, a = before[i], after[i]
                    print(
                        f"   {devices[i][0][-4:]}: {b['power']}/{b['brightness']} -> {a['power']}/{a['brightness']}"
                    )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    out_dir = Path(sys.argv[1])
    out_dir.mkdir(parents=True, exist_ok=True)
    asyncio.run(main(out_dir, sys.argv[2:4], json.loads(sys.argv[4])))
