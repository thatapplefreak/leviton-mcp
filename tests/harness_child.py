"""Runs the research harness against the fake cloud in a process of its own, so that tests
can send it real signals. Nothing here reaches the network.

  python -m tests.harness_child '<json config>'

The config gives the calls, extra command-line options, and "slow": a list of
[switch ID, body, seconds]. Before passing on the first PATCH of that body to that switch,
the transport prints ``SLOW <switch ID> <body>`` and waits that long, so a test can send a
signal while the request is in flight. ``hang_gets`` holds every GET, and prints
``HUNG GET``, so a test can send a signal during start-up. ``circuit`` runs circuit mode.
At the end it prints ``FINAL`` with both devices' state in the fake cloud, and ``PROBLEMS``
with what the fake recorded.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2

from leviton_mcp.leviton.adapter import Timings
from tests.cloud import HOUSE_HUB, FakeCloud, breaker, login_response

HARNESS = Path(__file__).parents[1] / "research" / "tools" / "server_live.py"


def load_harness() -> ModuleType:
    """The research harness, imported from its file (it is not part of the package)."""
    if "server_live" in sys.modules:
        return sys.modules["server_live"]
    spec = importlib.util.spec_from_file_location("server_live", HARNESS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["server_live"] = module  # its dataclasses look their module up there
    spec.loader.exec_module(module)
    return module


class HangGets(httpx2.AsyncBaseTransport):
    def __init__(self, inner: httpx2.AsyncBaseTransport) -> None:
        self.inner = inner

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == "GET":
            print("HUNG GET", flush=True)
            await asyncio.Event().wait()
        return await self.inner.handle_async_request(request)


class Slow(httpx2.AsyncBaseTransport):
    def __init__(self, inner: httpx2.AsyncBaseTransport, slow: list[list[Any]]) -> None:
        self.inner = inner
        self.slow = [(int(i), body, float(seconds)) for i, body, seconds in slow]

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.method == "PATCH":
            switch_id = int(request.url.path.rsplit("/", 1)[1])
            body = json.loads(request.content)
            for entry in self.slow:
                if entry[:2] == (switch_id, body):
                    self.slow.remove(entry)
                    print(f"SLOW {switch_id} {json.dumps(body)}", flush=True)
                    await asyncio.sleep(entry[2])
                    break
        return await self.inner.handle_async_request(request)


def main(config: dict[str, Any]) -> int:
    live = load_harness()
    cloud = FakeCloud(switch_reads=True, repeats_allowed=True)
    if config.get("circuit"):
        cloud.breakers[HOUSE_HUB] += [
            breaker("b30", "Sauna", "LB230-GST", 9, 2, 50, 0, 0, HOUSE_HUB),
        ]
    work = Path(tempfile.mkdtemp(prefix="harness-child-"))
    token_file = work / "token.json"
    token_file.write_text(json.dumps(login_response(created=datetime.now(UTC).isoformat())))
    if config.get("circuit"):
        argv = ["--out", str(work / "samples" / "run"), "--circuit", "Sauna",
                *config.get("extra", []), json.dumps(config["calls"])]  # fmt: skip
    else:
        argv = ["--out", str(work / "samples" / "run"), "--room", "Study", "--light", "Study Lamp",
                "--fan", "Den Fan", "--fan-room", "Den", *config.get("extra", []),
                json.dumps(config["calls"])]  # fmt: skip
    inner: httpx2.AsyncBaseTransport = Slow(cloud.transport(), config.get("slow", []))
    if config.get("hang_gets"):
        inner = HangGets(inner)
    try:
        status = asyncio.run(
            live.run(
                live.parse(argv),
                inner=inner,
                token_file=token_file,
                timings=Timings(request=10.0, retry_pause=0.05),
                samples_dir=work / "samples",
                settle=config.get("settle", 0.2),
                echo=lambda line: print(line, flush=True),
            )
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)
    final = {str(i): {k: cloud.switch(i)[k] for k in ("power", "brightness")} for i in (201, 202)}
    print("FINAL " + json.dumps(final), flush=True)
    print("PROBLEMS " + json.dumps(cloud.problems), flush=True)
    return status


if __name__ == "__main__":
    sys.exit(main(json.loads(sys.argv[1])))
