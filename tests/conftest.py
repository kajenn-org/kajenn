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

"""Shared ASGI-level test helpers, promoted from ``test_middleware_std.py``.

Every helper is a fixture returning a callable, so any test file can drive a
request through a composed server's ``__call__`` and read the recorded
messages without re-declaring the boilerplate: ``http_request`` runs one
request and returns the ``send`` messages; ``response_status`` /
``response_headers`` / ``response_body`` read that message list.

Beside those fixtures live ``LifespanRunner``, ``ask_app`` and ``get_answer_header``,
three plain callables: a front backed by a pool is driven INSIDE its own lifespan
scope, and its requests carry a cookie, a query string and a client address that
the fixtures above do not pack. The two mechanisms coexist on purpose — the
fixtures have a dozen consumers among the contract tests, and unifying them is
its own task, never smuggled into another change.

``start_server(server)`` runs the server's real lifespan startup once and waits
until every application answers: an ``AsgiServer`` registers its applications
disabled and each one answers 503 until its ``on_startup`` returned and
``_server`` received its ``ready``. The request helpers call it before driving
an ``AsgiServer``; ``stop_started_servers`` (autouse) runs the matching
shutdown at the end of the test.

``call``, ``exchange``, ``json_body``, ``read_samples``, ``value`` and
``running`` serve the metrics suites: one request through the server's ASGI
entry point, the samples of ``/_server/metrics`` read with an API key holding
only ``SERVER_METRICS``, and a server built from a configuration file running
inside its lifespan until every application is enabled.

``kajenn_home`` is autouse: no test ever reads the developer's real
``~/.kajenn``, whose ``config.py`` would otherwise layer itself under every
``AsgiServer(config=...)`` built here.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

import pytest
from genro_toolbox.smartasync import set_sync
from prometheus_client.parser import text_string_to_metric_families

from kajenn import AsgiServer, spawner
from kajenn.config import HOME_ENV
from kajenn.types import Message, Scope
from tests.storage_support import add_user, issue_token

# D22 (core 1b): the server's storage API is SYNCHRONOUS — StorageMixin pins
# ``set_sync()`` at construction and every task inherits it. The suite runs
# under the same dispatch the server runs under, so a storage node answers
# with a VALUE here exactly as it does in production.
set_sync()


@pytest.fixture(autouse=True)
def kajenn_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Autouse: point ``KAJENN_HOME`` at an empty per-test directory.

    A test that WANTS a defaults recipe writes its own ``config.py`` in the
    returned directory; every other test gets a home with nothing in it.
    """
    home = tmp_path / "kajenn_home"
    home.mkdir()
    monkeypatch.setenv(HOME_ENV, str(home))
    return home


#: The variable that makes coverage start in a child process.
COVERAGE_VARIABLE = "COVERAGE_PROCESS_CONFIG"


def measured(environment: dict[str, str]) -> dict[str, str]:
    """``environment`` for a process that a test starts itself, measured like the others."""
    if COVERAGE_VARIABLE in os.environ:
        return {**environment, COVERAGE_VARIABLE: os.environ[COVERAGE_VARIABLE]}
    return environment


@pytest.fixture(autouse=True)
def measured_processes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Autouse: coverage also measures the processes of the remote applications.

    Coverage starts in a child process when it finds its own variable there,
    and those processes do not inherit the environment of the server.
    """
    monkeypatch.setattr(spawner, "SYSTEM_VARIABLES",
                        (*spawner.SYSTEM_VARIABLES, COVERAGE_VARIABLE))


@pytest.fixture(autouse=True)
def import_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Autouse: the folders a test adds to ``sys.path`` (``write_site``) end with it."""
    monkeypatch.setattr(sys, "path", list(sys.path))


#: The lifespans ``start_server`` opened in the running test, by server identity.
STARTED: dict[int, LifespanRunner] = {}


async def start_server(server: Any) -> Any:
    """Run ``server``'s lifespan startup once and wait until every application answers.

    A server whose applications all answer already (a ``BaseServer``, an
    application driven alone) is returned as it is. Returns ``server``.
    """
    if not hasattr(server, "is_enabled") or id(server) in STARTED:
        return server
    if all(server.is_enabled(code) for code in server.applications):
        return server
    runner = STARTED[id(server)] = LifespanRunner(server)
    await runner.startup()
    async with asyncio.timeout(10):
        while not all(server.is_enabled(code) for code in server.applications):
            await asyncio.sleep(0.005)
    return server


@pytest.fixture(autouse=True)
async def stop_started_servers() -> Any:
    """Autouse: shut down every lifespan ``start_server`` opened during the test."""
    yield
    runners = list(STARTED.values())
    STARTED.clear()
    for runner in runners:
        await runner.shutdown()


@pytest.fixture
def http_request() -> Callable[..., object]:
    """Fixture: drive one request through a server at the ASGI level."""

    async def _http_request(
        server: object,
        path: str = "/",
        method: str = "GET",
        headers: list[tuple[bytes, bytes]] | None = None,
    ) -> list[Message]:
        scope: Scope = {"type": "http", "method": method, "path": path, "headers": headers or []}
        sent: list[Message] = []

        async def receive() -> Message:
            return {"type": "http.request"}

        async def send(message: Message) -> None:
            sent.append(message)

        await start_server(server)
        await server(scope, receive, send)  # type: ignore[operator]
        return sent

    return _http_request


@pytest.fixture
def response_status() -> Callable[[list[Message]], int]:
    """Fixture: the status of the ``http.response.start`` message."""

    def _response_status(sent: list[Message]) -> int:
        return next(m["status"] for m in sent if m["type"] == "http.response.start")

    return _response_status


@pytest.fixture
def response_headers() -> Callable[[list[Message]], dict[bytes, bytes]]:
    """Fixture: the ``http.response.start`` headers as a byte-keyed dict."""

    def _response_headers(sent: list[Message]) -> dict[bytes, bytes]:
        start = next(m for m in sent if m["type"] == "http.response.start")
        return dict(start["headers"])

    return _response_headers


@pytest.fixture
def response_body() -> Callable[[list[Message]], bytes]:
    """Fixture: the concatenated ``http.response.body`` bytes."""

    def _response_body(sent: list[Message]) -> bytes:
        return b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")

    return _response_body


class SseConnection:
    """A live SSE request: the response task plus the messages sent so far.

    ``sent[0]`` is the ``http.response.start``; each following message is one
    ``more_body`` chunk. The stream never ends on its own (the hub feed is
    infinite), so tests await the frames they expect and then ``close()`` —
    cancelling the response task, which unwinds the stream's ``finally``
    (hub unsubscribe).
    """

    def __init__(self, task: "asyncio.Task[None]", sent: list[Message]) -> None:
        self.task = task
        self.sent = sent

    def frames(self) -> list[bytes]:
        """The non-empty body chunks received so far (SSE wire records)."""
        return [
            m["body"]
            for m in self.sent
            if m["type"] == "http.response.body" and m.get("body")
        ]

    async def wait_frames(self, count: int, timeout: float = 2.0) -> list[bytes]:
        """Wait until ``count`` frames arrived (or fail the test on timeout)."""
        deadline = asyncio.get_running_loop().time() + timeout
        while len(self.frames()) < count:
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(
                    f"expected {count} SSE frames, got {len(self.frames())}: {self.frames()!r}"
                )
            await asyncio.sleep(0.01)
        return self.frames()

    async def close(self) -> None:
        """Cancel the response task (client gone) and swallow the cancellation."""
        self.task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.task


@pytest.fixture
def sse_request() -> Callable[..., object]:
    """Fixture: open a GET request that stays live and collects SSE frames.

    ``receive`` never resolves after the initial ``http.request`` — the
    connection stays open the way a real SSE client holds it.
    """

    async def _sse_request(
        server: object,
        path: str = "/",
        headers: list[tuple[bytes, bytes]] | None = None,
    ) -> SseConnection:
        scope: Scope = {
            "type": "http",
            "method": "GET",
            "path": path,
            "query_string": b"",
            "headers": list(headers or []),
        }
        sent: list[Message] = []
        started = asyncio.Event()

        async def receive() -> Message:
            if not started.is_set():
                started.set()
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.Event().wait()        # hold the connection open forever
            raise AssertionError("unreachable")

        async def send(message: Message) -> None:
            sent.append(message)

        await start_server(server)
        task = asyncio.get_running_loop().create_task(server(scope, receive, send))  # type: ignore[operator]
        # wait for the http.response.start so callers can read headers at once
        deadline = asyncio.get_running_loop().time() + 2.0
        while not sent:
            if task.done():
                task.result()                   # surface the failure
                raise AssertionError("stream ended before http.response.start")
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("no http.response.start within 2s")
            await asyncio.sleep(0.01)
        return SseConnection(task, sent)

    return _sse_request


class LifespanRunner:
    """The lifespan, driven the way a real ASGI runner drives it.

    The protocol is a conversation and not two calls: the server stays inside its
    lifespan scope between the startup and the shutdown, which is exactly the span
    a test wants to look at.
    """

    def __init__(self, server: Any) -> None:
        self.server = server
        self.sent: list[dict[str, Any]] = []
        self._inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._living: asyncio.Task[None] | None = None

    async def startup(self) -> None:
        STARTED[id(self.server)] = self
        self._living = asyncio.ensure_future(
            self.server({"type": "lifespan"}, self._inbox.get, self._send)
        )
        await self._inbox.put({"type": "lifespan.startup"})
        await self._answered("lifespan.startup.")

    async def shutdown(self) -> None:
        """Shut the lifespan down; a second call does nothing."""
        if STARTED.get(id(self.server)) is self:
            del STARTED[id(self.server)]
        if self._living is None or self._living.done():
            return
        await self._inbox.put({"type": "lifespan.shutdown"})
        await self._living

    async def _send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)

    async def _answered(self, prefix: str) -> None:
        while not any(message["type"].startswith(prefix) for message in self.sent):
            await asyncio.sleep(0)


async def ask_app(
    app: Any, path: str, cookies: dict[str, str] | None = None
) -> dict[str, Any]:
    """One ASGI request, answered: the status, the headers and the body.

    Args:
        app: the server or application to drive.
        path: the path of the request.
        cookies: what the browser carries, as name/value pairs; none by default.

    Returns:
        The answer as ``status`` / ``headers`` (decoded pairs) / ``body``.
    """
    headers = [(b"host", b"site.example")]
    if cookies:
        jar = "; ".join(f"{name}={value}" for name, value in cookies.items())
        headers.append((b"cookie", jar.encode()))
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "query_string": b"",
        "headers": headers,
        "scheme": "http",
        "client": ("10.0.0.1", 5555),
    }
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await start_server(app)
    await app(scope, receive, send)
    start = next(message for message in sent if message["type"] == "http.response.start")
    body = b"".join(
        message.get("body", b"") for message in sent if message["type"] == "http.response.body"
    )
    return {
        "status": start["status"],
        "headers": [(name.decode(), value.decode()) for name, value in start["headers"]],
        "body": body,
    }


def get_answer_header(answer: dict[str, Any], name: str) -> str | None:
    """One header of an answer, by name.

    Args:
        answer: what ``ask_app`` returned.
        name: the header to read, lowercase.

    Returns:
        Its value, or None when the answer carries no such header.
    """
    return next((value for key, value in answer["headers"] if key.lower() == name), None)


async def call(server: AsgiServer, method: str, path: str, body: bytes = b"",
               headers: list[tuple[bytes, bytes]] | None = None) -> dict[str, Any]:
    """One request through the server's ASGI entry point: status and body."""
    sent = await exchange(server, method, path, body, headers)
    start = next(message for message in sent if message["type"] == "http.response.start")
    answer = b"".join(message.get("body", b"") for message in sent
                      if message["type"] == "http.response.body")
    return {"status": start["status"], "body": answer}


async def exchange(server: AsgiServer, method: str, path: str, body: bytes = b"",
                   headers: list[tuple[bytes, bytes]] | None = None) -> list[dict[str, Any]]:
    """One request through the server's ASGI entry point: every message sent."""
    scope = {
        "type": "http", "method": method, "path": path, "query_string": b"",
        "headers": [(b"host", b"site.example"), *(headers or [])], "scheme": "http",
        "client": ("10.0.0.1", 5555),
    }
    sent: list[dict[str, Any]] = []
    requested = False
    staying = asyncio.Event()

    async def receive() -> dict[str, Any]:
        """The body once, then nothing: the client stays until the answer ends."""
        nonlocal requested
        if requested:
            await staying.wait()
        requested = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await server(scope, receive, send)
    return sent


async def read_samples(server: AsgiServer) -> list[Any]:
    """Every sample of ``/_server/metrics``, read with an API key holding only SERVER_METRICS."""
    add_user(server, "prometheus", ["SERVER_METRICS"], system=True)
    key = issue_token(server, "prometheus")
    answer = await call(server, "GET", "/_server/metrics",
                        headers=[(b"authorization", f"Bearer {key}".encode())])
    assert answer["status"] == 200
    return [sample for family in text_string_to_metric_families(answer["body"].decode())
            for sample in family.samples]


def value(samples: list[Any], name: str, **labels: str) -> float:
    """The value of the sample ``name`` with exactly ``labels`` (``app="_server"`` added)."""
    wanted = {"app": "_server", **labels}
    [found] = [sample.value for sample in samples
               if sample.name == name and sample.labels == wanted]
    return found


def json_body(data: dict[str, Any]) -> tuple[bytes, list[tuple[bytes, bytes]]]:
    """``data`` as a JSON body, with its ``content-type`` header."""
    return json.dumps(data).encode(), [(b"content-type", b"application/json")]


@asynccontextmanager
async def running(config: str):
    """A server built from ``config``, inside its lifespan, once every application is enabled."""
    server = AsgiServer(config=config)
    inbox: asyncio.Queue = asyncio.Queue()
    outbox: asyncio.Queue = asyncio.Queue()
    lifespan = asyncio.create_task(server(
        {"type": "lifespan", "asgi": {"version": "3.0"}}, inbox.get, outbox.put))
    await inbox.put({"type": "lifespan.startup"})
    assert (await outbox.get())["type"] == "lifespan.startup.complete"
    try:
        async with asyncio.timeout(30):
            while not all(server.is_enabled(code) for code in server.applications):
                await asyncio.sleep(0.05)
        yield server
    finally:
        await inbox.put({"type": "lifespan.shutdown"})
        await outbox.get()
        await lifespan
