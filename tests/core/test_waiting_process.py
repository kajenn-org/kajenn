# Copyright 2025 Softwell S.r.l.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""The process of a remote application that a platform starts (kajenn#198).

``python -m kajenn.remote --wait`` starts before, after or without its server.
Each test runs the real process against a dispatcher on ``ws://`` where the test
plays the server: it decides when the server is there, what it answers and when
it stops answering. A kbus ``remote_call`` answered by the process says that the
application serves.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import logging
import os
import signal
import socket as sockets
import sys
import time
from pathlib import Path
from typing import Any

import kbus
import pytest
from genro_tytx import from_tytx

from kajenn import AsgiServer
from kajenn.config.transport import dump_configuration
from kajenn.remote import entry as entry_module
from kajenn.remote.entry import ServerEntry

from tests.conftest import measured

SHOP = '''
import asyncio
import os
import socket
import time

from kajenn import RoutedApplication
from kajenn.lifespan import FatalBootError

PLAN = os.environ.get("SHOP_PLAN", "")
print("imported", flush=True)


class Shop(RoutedApplication):
    async def on_startup(self):
        print("on_startup", flush=True)
        if PLAN == "slow":
            time.sleep(17)
        while PLAN.startswith("until ") and not os.path.exists(PLAN[6:]):
            time.sleep(0.05)
        while PLAN.startswith("awaits ") and not os.path.exists(PLAN[7:]):
            await asyncio.sleep(0.05)
        if PLAN == "endless":
            await asyncio.Event().wait()
        if PLAN == "fatal":
            raise FatalBootError("the database is down")
        if PLAN.startswith("needs ") and not os.path.exists(PLAN[6:]):
            raise ConnectionError("the database is down")

    def on_shutdown(self):
        print("on_shutdown", flush=True)

    def pid(self):
        return os.getpid()

    def listening(self):
        """The ports of the TCP sockets without the other end."""
        ports = []
        for name in os.listdir("/dev/fd"):
            try:
                found = socket.socket(fileno=os.dup(int(name)))
            except OSError:
                continue
            with found:
                if found.family == socket.AF_INET:
                    try:
                        found.getpeername()
                    except OSError:
                        ports.append(found.getsockname()[1])
        return ports

    def block(self):
        asyncio.get_running_loop().call_later(0.2, time.sleep, 60)
'''

RECIPE = '''
from kajenn.config.templates import CONFIGURATION_TEMPLATES


class Recipe(CONFIGURATION_TEMPLATES["default"]):
    def applications_section(self, cfg):
        cfg.applications().application(
            code="shop", mount="shop", app_class="waiting_shop:Shop", spawner="subprocess")
'''


class Platform:
    """The two sides around the process: the server the test plays, and who starts the process."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        (folder / "waiting_shop.py").write_text(SHOP)
        (folder / "config.py").write_text(RECIPE)
        self.configuration = dump_configuration(AsgiServer(config=str(folder / "config.py")).config,
                                                "shop")
        self.port, self.probes = free_port(), free_port()
        self.credential = folder / "secret-of-shop"
        self.credential.write_text("first\n")
        self.output = folder / "output"
        self.asked: list[str] = []
        self.joined: list[dict[str, Any]] = []
        self.refusal: Exception | None = None
        self.holds: str | None = None
        self.dispatcher: kbus.Dispatcher | None = None
        self.processes: list[asyncio.subprocess.Process] = []

    async def start_server(self, credential: str = "first") -> None:
        dispatcher = self.dispatcher = kbus.Dispatcher({"server": "s", "shop": credential})
        await dispatcher.listen(f"ws://127.0.0.1:{self.port}/kbus")
        self.member = kbus.Member("server", secret="s", handler=self.answer)
        await self.member.connect(dispatcher)

    async def disconnect(self) -> None:
        """Drop the connection of the process, as a server does when no ping is answered."""
        self.dispatcher.disconnect("shop", self.dispatcher.connection_id("shop"))
        await until(lambda: self.dispatcher.connection_id("shop") is None)

    async def stop_server(self) -> None:
        if self.dispatcher is not None:
            await self.dispatcher.close()
            self.dispatcher = None

    async def answer(self, message: kbus.Message, reply: Any) -> None:
        """The server's side of ``configuration`` and ``joined``."""
        route = message.meta["route"]
        self.asked.append(route)
        if route == self.holds:
            await asyncio.Event().wait()
        if route == "joined":
            self.joined.append(message.meta)
            await reply.send(kbus.Message())
        elif self.refusal is not None:
            raise self.refusal
        else:
            await reply.send(kbus.Message({}, self.configuration))

    async def start(self, *options: str, plan: str = "", **variables: str) -> asyncio.subprocess.Process:
        with self.output.open("ab") as output:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-P", "-m", "kajenn.remote", "--path", str(self.folder), *options,
                stdout=output, stderr=output, env=measured({
                    "PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "SHOP_PLAN": plan,
                    "KAJENN_KBUS_PARENT": f"ws://shop@127.0.0.1:{self.port}/kbus",
                    "KAJENN_WORKER_CREDENTIAL_FILE": str(self.credential), **variables}))
        self.processes.append(process)
        return process

    async def close(self) -> None:
        for process in self.processes:
            if process.returncode is None:
                process.kill()
                await process.wait()
        await self.stop_server()

    @property
    def log(self) -> str:
        return self.output.read_text() if self.output.exists() else ""

    async def call(self, method: str) -> Any:
        reply = await self.member.call("shop.remote_call", kbus.Message(
            {"method": method}, b'{"args": [], "kwargs": {}}::JS'))
        return from_tytx(reply.payload.decode(), "json")

    async def serves(self, process: asyncio.subprocess.Process, times: int = 1) -> None:
        await until(lambda: len(self.joined) >= times)
        assert await self.call("pid") == process.pid

    async def probe(self, path: str, port: int | None = None) -> int | None:
        """The status of a probe, ``None`` when nothing answers in a second."""
        def ask() -> int | None:
            connection = http.client.HTTPConnection("127.0.0.1", port or self.probes, timeout=1)
            with contextlib.closing(connection):
                try:
                    connection.request("GET", path)
                    return connection.getresponse().status
                except OSError:
                    return None
        return await asyncio.to_thread(ask)

    async def states(self, port: int | None = None) -> tuple[int | None, int | None]:
        return await self.probe("/live", port), await self.probe("/ready", port)


def free_port() -> int:
    with sockets.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


async def until(condition: Any, seconds: float = 15) -> None:
    deadline = time.monotonic() + seconds
    while True:
        value = condition()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return
        assert time.monotonic() < deadline, "the condition never became true"
        await asyncio.sleep(0.05)


async def ended(process: asyncio.subprocess.Process, seconds: float = 15) -> int:
    return await asyncio.wait_for(process.wait(), seconds)


@pytest.fixture
async def platform(tmp_path):
    platform = Platform(tmp_path)
    yield platform
    await platform.close()


async def test_the_process_starts_before_its_server_and_then_serves(platform):
    process = await platform.start("--wait", KAJENN_WORKER_PROBE_PORT=str(platform.probes))
    await until(lambda: "waits for its server" in platform.log)
    assert await platform.states() == (200, 503)
    assert "imported" not in platform.log
    await platform.start_server()
    await platform.serves(process)
    await until(lambda: is_ready(platform))
    assert await platform.probe("/anything") == 404
    assert "first" not in platform.log

    await platform.stop_server()
    assert await ended(process) == 0
    assert "on_shutdown" in platform.log


async def test_a_new_process_enters_when_the_server_comes_back(platform):
    await platform.start_server()
    first = await platform.start("--wait")
    await platform.serves(first)
    await platform.stop_server()
    await ended(first)
    second = await platform.start("--wait")
    await platform.start_server()
    await platform.serves(second, times=2)


async def test_without_wait_the_process_ends_at_once(platform):
    process = await platform.start()
    assert await ended(process) != 0
    assert "Unreachable" in platform.log and "first" not in platform.log


async def test_a_credential_changed_during_the_wait_is_read_again(platform):
    await platform.start_server("second")
    platform.credential.unlink()
    process = await platform.start("--wait")
    await until(lambda: "cannot be read" in platform.log)
    assert "FileNotFoundError" in platform.log
    platform.credential.write_text(" \n")
    await until(lambda: "is empty" in platform.log)
    platform.credential.write_bytes(b"\xff\xfe")
    await until(lambda: "UnicodeDecodeError" in platform.log)
    platform.credential.write_text("first")
    await until(lambda: "Rejected" in platform.log)
    assert "on_startup" not in platform.log and platform.asked == []
    platform.credential.write_text("second\n")
    await platform.serves(process)
    assert "application 'shop' waits for its server" in platform.log
    for private in ("first", "second", str(platform.folder), "secret-of-shop"):
        assert private not in platform.log


async def test_a_refused_protocol_is_asked_again(platform):
    platform.refusal = kbus.Refused("this server speaks protocol 0")
    await platform.start_server()
    process = await platform.start("--wait")
    await until(lambda: platform.asked.count("configuration") >= 2)
    assert "speaks protocol 0" in platform.log
    platform.refusal = None
    await platform.serves(process)


async def test_an_attempt_without_an_answer_ends_and_the_next_one_enters(platform):
    """The server admits the process, and gives no configuration for more than one attempt."""
    platform.holds = "configuration"
    await platform.start_server()
    process = await platform.start("--wait")
    await until(lambda: "no answer in 10 seconds" in platform.log)
    platform.holds = None
    await platform.serves(process)
    assert "already in use" not in platform.log


@pytest.mark.parametrize("moment", ["pause", "attempt"])
async def test_sigterm_ends_the_wait_at_once(platform, moment):
    if moment == "attempt":
        platform.holds = "configuration"
        await platform.start_server()
    process = await platform.start("--wait")
    await until(lambda: platform.asked if moment == "attempt" else "waits" in platform.log)
    began = time.monotonic()
    process.send_signal(signal.SIGTERM)
    assert await ended(process) == 0
    assert time.monotonic() - began < 1
    assert "on_startup" not in platform.log


@pytest.mark.parametrize("plan", ["needs", "fatal"])
async def test_a_failed_startup_is_told_and_ends_the_process(platform, plan):
    database = platform.folder / "database"
    await platform.start_server()
    process = await platform.start("--wait", plan=f"needs {database}" if plan == "needs" else plan)
    assert await ended(process) == 1
    assert [meta["started"] for meta in platform.joined] == [False]
    database.touch()
    again = await platform.start("--wait", plan=f"needs {database}")
    await platform.serves(again, times=2)
    assert [meta["started"] for meta in platform.joined] == [False, True]


async def test_a_failed_startup_ends_the_process_without_a_confirmation(platform):
    platform.holds = "joined"
    await platform.start_server()
    process = await platform.start("--wait", plan="needs /nowhere")
    assert await ended(process, 25) == 1


@pytest.mark.parametrize("plan", ["until", "awaits"])
async def test_sigterm_during_the_startup_ends_the_process_without_a_join(platform, plan):
    await platform.start_server()
    built = platform.folder / "built"
    process = await platform.start("--wait", plan=f"{plan} {built}")
    await until(lambda: "on_startup" in platform.log)
    process.terminate()
    built.touch()
    assert await ended(process) == 0
    assert platform.asked == ["configuration"]
    assert platform.log.count("on_shutdown") == 1


async def test_sigterm_during_the_join_ends_the_process(platform):
    platform.holds = "joined"
    await platform.start_server()
    process = await platform.start("--wait", KAJENN_WORKER_PROBE_PORT=str(platform.probes))
    await until(lambda: "joined" in platform.asked)
    assert await platform.states() == (200, 503)
    process.terminate()
    assert await ended(process) == 0
    assert platform.asked == ["configuration", "joined"]
    assert platform.log.count("on_shutdown") == 1


@pytest.fixture
async def building(platform):
    """A process whose ``on_startup`` blocks the event loop until ``built`` is there."""
    await platform.start_server()
    built = platform.folder / "built"
    process = await platform.start("--wait", plan=f"until {built}",
                                   KAJENN_WORKER_PROBE_PORT=str(platform.probes))
    await until(lambda: "on_startup" in platform.log)
    return process, built


@pytest.mark.parametrize("restarted", [False, True])
async def test_a_connection_lost_during_the_startup_does_not_build_again(
        platform, building, restarted):
    process, built = building
    await platform.disconnect()
    if restarted:
        await platform.stop_server()
        platform.credential.write_text("second\n")
        await platform.start_server("second")
    built.touch()
    await platform.serves(process)
    assert await platform.states() == (200, 200)
    assert platform.log.count("on_startup") == 1
    assert "on_shutdown" not in platform.log
    process.terminate()
    assert await asyncio.wait_for(process.wait(), 10) == 0


async def test_another_configuration_after_the_startup_ends_the_process(platform, building):
    process, built = building
    await platform.disconnect()
    await platform.stop_server()
    (platform.folder / "config.py").write_text(RECIPE.replace('mount="shop"', 'mount="store"'))
    platform.configuration = dump_configuration(
        AsgiServer(config=str(platform.folder / "config.py")).config, "shop")
    await platform.start_server()
    built.touch()
    assert await asyncio.wait_for(process.wait(), 10) == 1
    assert "the configuration of 'shop' changed" in platform.log
    assert platform.log.count("on_shutdown") == 1
    assert platform.joined == []


async def test_sigterm_ends_the_process_that_enters_again(platform, building):
    process, built = building
    await platform.disconnect()
    await platform.stop_server()
    built.touch()
    await until(lambda: "it enters again" in platform.log)
    process.terminate()
    assert await asyncio.wait_for(process.wait(), 5) == 0
    assert platform.log.count("on_shutdown") == 1


async def test_a_built_application_waits_for_its_server_a_limited_time(platform, monkeypatch):
    monkeypatch.setattr(entry_module, "REENTRY_TIMEOUT", 0.3)
    entry = ServerEntry({"KAJENN_KBUS_PARENT": f"ws://shop:first@127.0.0.1:{platform.port}/kbus"})
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(entry.enter_again(None, platform.configuration), 5)


async def test_without_wait_a_failed_startup_leaves_the_process_connected(platform):
    await platform.start_server()
    process = await platform.start(plan="needs /nowhere")
    await platform.serves(process)
    assert [meta["started"] for meta in platform.joined] == [False]


async def test_a_long_construction_is_live_and_a_blocked_application_is_not(platform):
    """A block of 17 seconds in the construction, then one of a minute while it serves."""
    await platform.start_server()
    process = await platform.start("--wait", plan="slow",
                                   KAJENN_WORKER_PROBE_PORT=str(platform.probes))
    await until(lambda: "on_startup" in platform.log)
    seen = set()
    while not platform.joined:
        seen.add(await platform.states())
        await asyncio.sleep(0.5)
    await platform.serves(process)
    assert seen <= {(200, 503), (200, 200)} and (200, 503) in seen
    await platform.call("block")
    began = time.monotonic()
    await until(lambda: is_down(platform), 30)
    assert time.monotonic() - began > 10


async def is_ready(platform: Platform) -> bool:
    return await platform.states() == (200, 200)


async def is_down(platform: Platform) -> bool:
    return await platform.states() == (503, 503)


async def test_a_construction_past_its_limit_is_not_live(platform):
    """The event loop is free: the application waits for something that does not arrive."""
    await platform.start_server()
    await platform.start("--wait", plan="endless", KAJENN_WORKER_PROBE_PORT=str(platform.probes),
                         KAJENN_WORKER_STARTUP_TIMEOUT="3")
    await until(lambda: "on_startup" in platform.log)
    assert await platform.states() == (200, 503)
    await until(lambda: is_down(platform), 10)


@pytest.mark.parametrize("asked", [False, True])
async def test_the_process_listens_only_when_it_is_asked(platform, asked):
    variables = {"KAJENN_WORKER_PROBE_PORT": str(platform.probes)} if asked else {}
    await platform.start_server()
    process = await platform.start("--wait", **variables)
    await platform.serves(process)
    assert await platform.call("listening") == ([platform.probes] if asked else [])


async def test_the_log_repeats_a_reason_only_when_it_changes(tmp_path, monkeypatch, caplog):
    for name, value in (("FIRST_PAUSE", 0.01), ("LONGEST_PAUSE", 0.02)):
        monkeypatch.setattr(entry_module, name, value)
    credential = tmp_path / "secret-of-shop"
    credential.write_text("first")
    entry = ServerEntry({"KAJENN_KBUS_PARENT": f"ws://shop@127.0.0.1:{free_port()}/kbus",
                         "KAJENN_WORKER_CREDENTIAL_FILE": str(credential)})

    async def handler(message: kbus.Message, reply: Any) -> None:
        raise AssertionError("nobody speaks to this process")

    with caplog.at_level(logging.WARNING):
        entering = asyncio.create_task(entry.enter(handler))
        await asyncio.sleep(0.5)
        assert len(caplog.records) == 1
        credential.unlink()
        await until(lambda: len(caplog.records) == 2)
        await asyncio.sleep(0.2)
        monkeypatch.setattr(entry_module, "SAME_REASON_INTERVAL", 0.1)
        await until(lambda: len(caplog.records) >= 4)
        entering.cancel()
        await asyncio.wait({entering})
    assert "first" not in caplog.text and "secret-of-shop" not in caplog.text
