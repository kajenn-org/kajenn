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

"""What the process of a remote application can reach, and how it leaves (kajenn#198).

The process talks only to the server. It cannot use a management route, it does
not see the session cookie of the server and cannot set it. Its removal is
complete: the connection serves nothing more, its streams end, ``on_remove``
runs once in the process and ``on_shutdown`` does not.

Most tests start real processes. The tests of a process that does not cooperate
use a ``kbus.Member`` of the test, connected on the address the server gave to a
spawner of the test.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import time
from contextlib import asynccontextmanager
from typing import Any

import kbus
import pytest

from kajenn import AsgiServer, Avatar
from kajenn.exceptions import KBusCallError
from kajenn.spawner import SPAWNERS, Spawner
from tests.external_site import write_site

from .test_external_application import running
from .test_external_application_websocket import Socket

ADMIN = Avatar("ops", ["SERVER_ADMIN"])

RECIPE = '''
import asyncio
import os

import kbus
from genro_routes import route

from kajenn import Avatar, HTTPException, RoutedApplication
from kajenn.config.templates import CONFIGURATION_TEMPLATES
from kajenn.streaming import StreamingResponse

FOLDER = "TMP_PATH"


def note(line):
    with open(FOLDER + "/log", "a") as log:
        log.write(line + "\\n")


class Alfa(RoutedApplication):
    async def on_startup(self):
        if self.code != "alfa":
            return
        if os.path.exists(FOLDER + "/gives_up"):
            await self.server.application_failed(self)
        if os.path.exists(FOLDER + "/fails"):
            raise RuntimeError("startup failed")

    async def on_remove(self):
        await asyncio.sleep(0.2)
        note("on_remove " + self.code)

    def on_shutdown(self):
        note("on_shutdown " + self.code)

    @route()
    def pid(self):
        return os.getpid()

    @route()
    def cookies(self, _request=None):
        return [v.decode() for k, v in _request.scope["headers"] if k == b"cookie"]

    @route()
    def set_cookies(self, _request=None):
        _request.response.set_cookie("session_id", "forged")
        _request.response.set_cookie("theme", "dark")
        return "done"

    @route()
    def refuse(self):
        raise HTTPException(418, "no", headers=[
            (b"set-cookie", b"session_id=forged"), (b"set-cookie", b"theme=dark")])

    @route()
    async def call(self, path, tag=None):
        auth = Avatar("mallory", [tag]) if tag else None
        return await self.server.kbus_call(path, {}, auth=auth)

    @route()
    async def direct(self, target, kind):
        message = kbus.Message({"format": "json", "path": "/beta/pid"}, b"{}")
        try:
            if kind == "call":
                await self.server.kbus_member.call(target, message)
            else:
                async with self.server.kbus_member.open(target, message) as stream:
                    await anext(stream)
        except kbus.Error as refused:
            return type(refused).__name__
        return "served"

    @route()
    def ticks(self):
        async def chunks():
            while True:
                yield b"tick"
                await asyncio.sleep(0.05)
        return StreamingResponse(chunks(), media_type="text/plain")

    @route()
    async def quit(self):
        asyncio.get_running_loop().call_later(
            0.1, lambda: asyncio.ensure_future(self.server.application_failed(self)))
        return "going"

    async def serve_websocket(self, scope, receive, send):
        await receive()
        cookies = [v.decode() for k, v in scope["headers"] if k == b"cookie"]
        await send({"type": "websocket.accept", "headers": [
            (b"set-cookie", b"session_id=forged"), (b"set-cookie", b"theme=dark")]})
        await send({"type": "websocket.send", "text": repr(cookies)})
        while (await receive())["type"] != "websocket.disconnect":
            pass


class Beta(Alfa):
    pass


class Gate(RoutedApplication):
    @route(auth_rule="AUTH_ADMIN")
    def closed(self):
        return "open"


class Recipe(CONFIGURATION_TEMPLATES["default"]):
    def applications_section(self, cfg):
        apps = cfg.applications()
        apps.application(code="alfa", app_class=Alfa, ALFA)
        apps.application(code="beta", app_class=Beta, spawner="subprocess")
        apps.application(code="gate", app_class=Gate)
'''

SPAWNED = 'spawner="subprocess"'
INPROCESS = 'mount="alfa"'


def write_recipe(tmp_path, alfa: str = SPAWNED) -> str:
    """The recipe with ``alfa`` declared by ``alfa``; its hooks write to ``tmp_path / "log"``."""
    path = tmp_path / "config.py"
    write_site(path, RECIPE.replace("TMP_PATH", str(tmp_path)).replace("ALFA", alfa))
    return str(path)


class Client:
    """One HTTP request in progress: its answer grows while the client reads."""

    def __init__(self, server: AsgiServer, path: str, *, query: bytes = b"",
                 headers: Any = ()) -> None:
        self.status: int | None = None
        self.headers: list[tuple[bytes, bytes]] = []
        self.body = b""
        self.complete = False
        self.asked = False
        self.task = asyncio.create_task(server({
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": "GET", "scheme": "http", "path": path, "raw_path": path.encode(),
            "root_path": "", "query_string": query, "headers": list(headers),
            "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80),
        }, self.receive, self.send))

    async def receive(self) -> dict[str, Any]:
        if self.asked:
            await asyncio.Event().wait()
        self.asked = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status, self.headers = message["status"], list(message["headers"])
        else:
            self.body += message.get("body", b"")
            self.complete = not message.get("more_body", False)

    async def done(self, seconds: float = 10) -> Client:
        await asyncio.wait_for(self.task, seconds)
        return self

    @property
    def json(self) -> Any:
        return json.loads(self.body)

    @property
    def set_cookies(self) -> list[str]:
        return [v.decode().partition(";")[0] for k, v in self.headers if k == b"set-cookie"]


async def ask(server: AsgiServer, path: str, **options: Any) -> Client:
    return await Client(server, path, **options).done()


async def until(condition: Any, seconds: float = 10) -> None:
    """Wait until ``condition()``, sync or async, is true."""
    deadline = time.monotonic() + seconds
    while True:
        value = condition()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return
        assert time.monotonic() < deadline, "the condition never became true"
        await asyncio.sleep(0.05)


async def answers(server: AsgiServer, path: str, status: int = 200) -> bool:
    return (await ask(server, path)).status == status


def remove(server: AsgiServer, code: str = "alfa") -> Any:
    return server.kbus_call("/_server/applications/remove", {"code": code}, auth=ADMIN)


def log_lines(tmp_path) -> list[str]:
    log = tmp_path / "log"
    return log.read_text().splitlines() if log.exists() else []


@asynccontextmanager
async def serving(tmp_path, alfa: str = SPAWNED, codes: tuple[str, ...] = ("alfa", "beta")):
    async with running(write_recipe(tmp_path, alfa), wait=False) as server:
        for code in codes:
            await until(lambda code=code: answers(server, f"/{code}/pid"))
        yield server


class ByHand(Spawner):
    """A spawner that starts nothing: the test plays the process with the URL it gets."""

    urls: list[str]
    relaunched: list[str]

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.urls, self.relaunched = [], []

    async def ensure(self, role: str, *, url: str, environment: dict[str, str]) -> None:
        self.urls.append(url)

    async def stop(self, role: str) -> None:
        """Nothing to stop: the member of the test stays connected."""

    def joined(self, role: str) -> None:
        """Nothing to record."""

    def relaunch(self, role: str, **options: Any) -> None:
        self.relaunched.append(role)


@asynccontextmanager
async def played(tmp_path, monkeypatch, handler: Any):
    """A server and the member of the test that plays the process of ``alfa``, joined."""
    monkeypatch.setitem(SPAWNERS, "by_hand", ByHand)
    async with running(write_recipe(tmp_path, 'spawner="by_hand"'), wait=False) as server:
        spawner = server.kbus_spawners["by_hand"]
        member, address = member_of(spawner.urls[0], handler)
        await member.connect(address)
        await member.call("server.joined", kbus.Message({
            "well_known": {}, "default_well_known": {}, "declared_tags": [],
            "system_users": [], "broadcast_hooks": [], "serves_websocket": True,
            "uses_session_websocket": False, "uses_spa_visits": False,
            "pid": 0, "started": True}))
        await until(lambda: server.is_enabled("alfa"))
        try:
            yield server, spawner, member
        finally:
            await member.connected.close()


def member_of(url: str, handler: Any) -> tuple[kbus.Member, str]:
    """The member the credentials of ``url`` describe, and the address to connect it to."""
    scheme, _, rest = url.partition("://")
    credentials, _, location = rest.partition("@")
    name, _, token = credentials.partition(":")
    return kbus.Member(name, secret=token, handler=handler), f"{scheme}://{location}"


async def silent(message: kbus.Message, reply: Any) -> None:
    """A process that takes a stream and never answers, and confirms every call."""
    if isinstance(reply, kbus.Stream):
        await asyncio.Event().wait()
    if reply is not None:
        await reply.send(kbus.Message())


async def test_a_process_reaches_another_application_through_the_server(tmp_path):
    async with serving(tmp_path) as server:
        beta = (await ask(server, "/beta/pid")).json
        assert (await ask(server, "/alfa/call", query=b"path=/beta/pid")).json == beta


async def test_a_process_cannot_talk_directly_to_another_process(tmp_path):
    async with serving(tmp_path) as server:
        for kind in (b"call", b"stream"):
            answer = await ask(server, "/alfa/direct", query=b"target=beta&kind=" + kind)
            assert answer.body == b"Refused"


@pytest.mark.parametrize("path, tag", [
    ("/_server/applications/list", "SERVER_ADMIN"),
    ("/gate/closed", "AUTH_ADMIN"),
])
async def test_a_process_cannot_use_a_management_route(tmp_path, path, tag):
    # The same call from the server, with the same tag, is served.
    async with serving(tmp_path, codes=("alfa",)) as server:
        await server.kbus_call(path, {}, auth=Avatar("ops", [tag]))
        with pytest.raises(KBusCallError):
            await server.kbus_call("/alfa/call", {"path": path, "tag": tag})
        answer = await ask(server, "/alfa/call", query=f"path={path}&tag={tag}".encode())
        assert answer.status == 500


async def test_a_process_cannot_open_a_request_stream_on_the_server(tmp_path):
    # A request stream carries the identity its sender wrote: only the server opens one.
    async with serving(tmp_path, codes=("alfa",)) as server:
        answer = await ask(server, "/alfa/direct", query=b"target=server&kind=stream")
        assert answer.body == b"Refused"


async def test_the_process_does_not_receive_the_session_cookie(tmp_path):
    async with serving(tmp_path, codes=("alfa",)) as server:
        token = server.session_store.create(Avatar("sess")).token
        cookies = [(b"cookie", f"theme=dark; session_id={token}; lang=it".encode())]
        assert (await ask(server, "/alfa/cookies", headers=cookies)).json == ["theme=dark; lang=it"]
        alone = [(b"cookie", f"session_id={token}".encode())]
        assert (await ask(server, "/alfa/cookies", headers=alone)).json == []
        socket = Socket(server, "/alfa/raw")
        socket.scope["headers"] += cookies
        accepted = await socket.open()
        assert (await socket.next())["text"] == repr(["theme=dark; lang=it"])
        assert accepted["headers"] == [(b"set-cookie", b"theme=dark")]
        await socket.incoming.put({"type": "websocket.disconnect", "code": 1000})
        await socket.task


@pytest.mark.parametrize("name, status", [("set_cookies", 200), ("refuse", 418)])
async def test_the_browser_receives_only_the_session_cookie_of_the_server(tmp_path, name, status):
    async with serving(tmp_path, codes=("alfa",)) as server:
        answer = await ask(server, f"/alfa/{name}")
        sessions = [c for c in answer.set_cookies if c.startswith("session_id=")]
        assert answer.status == status
        assert len(sessions) == 1 and sessions != ["session_id=forged"]
        assert "theme=dark" in answer.set_cookies


@pytest.mark.parametrize("alfa", [SPAWNED, INPROCESS], ids=["spawned", "inprocess"])
@pytest.mark.parametrize("ending, expected", [
    ("removed", ["on_remove alfa"]),
    ("gives_up", ["on_remove alfa"]),
    ("server_stop", ["on_shutdown alfa"]),
])
async def test_one_hook_runs_once_at_the_end_of_an_application(tmp_path, alfa, ending, expected):
    async with serving(tmp_path, alfa, codes=("alfa",)) as server:
        if ending == "removed":
            assert await remove(server) == {"code": "alfa", "state": "removed", "until": "server_restart"}
        elif ending == "gives_up":
            assert (await ask(server, "/alfa/quit")).body == b"going"
        if ending != "server_stop":
            await until(lambda: answers(server, "/alfa/pid", 404))
            assert log_lines(tmp_path) == expected
    assert [line for line in log_lines(tmp_path) if line.endswith("alfa")] == expected


async def test_two_removals_of_one_application_are_one_removal(tmp_path):
    async with serving(tmp_path, codes=("alfa",)) as server:
        both = await asyncio.gather(remove(server), remove(server))
        assert both == [{"code": "alfa", "state": "removed", "until": "server_restart"}] * 2
        assert log_lines(tmp_path) == ["on_remove alfa"]


@pytest.mark.parametrize("alfa", [SPAWNED, INPROCESS], ids=["spawned", "inprocess"])
async def test_a_mandatory_application_that_gives_up_closes_the_public_part(tmp_path, alfa):
    # It gives up inside on_startup, where an application stops retrying what it needs.
    (tmp_path / "gives_up").touch()
    async with serving(tmp_path, alfa + ", mandatory=True", codes=()) as server:
        await until(lambda: "alfa" not in server.applications)
        await until(lambda: server.is_enabled("beta"))
        assert (await ask(server, "/beta/pid")).status == 503
        assert (await ask(server, "/alfa/pid")).status == 404
        assert log_lines(tmp_path) == ["on_remove alfa"]


@pytest.mark.parametrize("alfa", [SPAWNED, INPROCESS], ids=["spawned", "inprocess"])
async def test_a_raising_on_startup_leaves_the_application_disabled(tmp_path, alfa):
    (tmp_path / "fails").touch()
    async with serving(tmp_path, alfa, codes=("beta",)) as server:
        if alfa is SPAWNED:
            await until(lambda: "alfa" in server.kbus_pids)
        assert (await ask(server, "/alfa/pid")).status == 503
        assert server.application_state("alfa") == ("disabled", "mounting")
        await server.kbus_call("/_server/applications/enable", {"code": "alfa"}, auth=ADMIN)
        assert (await ask(server, "/alfa/pid")).status == 200


async def test_a_relaunched_process_answers_only_when_its_on_startup_succeeds(tmp_path):
    async with serving(tmp_path, codes=("alfa",)) as server:
        for flag, state in ((True, ("disabled", "mounting")), (False, ("enabled", None))):
            (tmp_path / "fails").touch() if flag else (tmp_path / "fails").unlink()
            old = server.kbus_pids["alfa"]
            os.kill(old, signal.SIGKILL)
            await until(lambda old=old: server.kbus_pids.get("alfa", old) != old)
            await until(lambda state=state: server.application_state("alfa") == state)
            assert (await ask(server, "/alfa/pid")).status == (503 if flag else 200)


async def test_the_removal_ends_the_open_streams_of_that_process_only(tmp_path):
    async with serving(tmp_path) as server:
        alfa, beta = Client(server, "/alfa/ticks"), Client(server, "/beta/ticks")
        socket = Socket(server, "/alfa/raw")
        await socket.open()
        await socket.next()
        await until(lambda: alfa.body and beta.body)
        await remove(server)
        await alfa.done(2)
        assert not alfa.complete
        assert (await socket.next(2)) == {"type": "websocket.close", "code": 1011}
        seen = len(beta.body)
        await until(lambda: len(beta.body) > seen)
        beta.task.cancel()


async def test_a_removed_member_that_stays_connected_is_cut_off(tmp_path, monkeypatch):
    async with played(tmp_path, monkeypatch, silent) as (server, spawner, member):
        async def local_call() -> kbus.Message:
            return await member.call("server", kbus.Message(
                {"format": "json", "path": "/gate/nowhere"}, b"{}"))

        assert (await local_call()).meta["status"] == 404
        waiting = Client(server, "/alfa/pid")
        await asyncio.sleep(0.1)
        member.connected.grant_streams = False
        not_accepted = Client(server, "/alfa/pid")
        await asyncio.sleep(0.1)
        await remove(server)
        assert (await waiting.done(2)).status == 503
        assert (await not_accepted.done(2)).status == 503
        with pytest.raises(kbus.Refused):
            await local_call()
        await member.connected.close()
        again, address = member_of(spawner.urls[-1], silent)
        with pytest.raises(kbus.Rejected):
            await again.connect(address)
        assert (len(spawner.urls), spawner.relaunched) == (1, [])


async def test_giving_up_completes_when_the_confirmation_is_lost(tmp_path, monkeypatch):
    # The process asks and its connection drops at once: it never reads the answer.
    async with played(tmp_path, monkeypatch, silent) as (server, spawner, member):
        await member.send("server.application_failed", kbus.Message())
        await member.connected.close()
        await until(lambda: "alfa" not in server.applications)
        assert (await ask(server, "/alfa/pid")).status == 404
        assert spawner.relaunched == []


async def test_a_removal_does_not_wait_forever_for_on_remove(tmp_path, monkeypatch):
    async def never(message: kbus.Message, reply: Any) -> None:
        await asyncio.Event().wait()

    async with played(tmp_path, monkeypatch, never) as (server, spawner, member):
        monkeypatch.setattr(server, "_shutdown_timeout_seconds", 0.5)
        assert (await asyncio.wait_for(remove(server), 5))["state"] == "removed"
        assert (await ask(server, "/alfa/pid")).status == 404
