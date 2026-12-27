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
"""What the process of a remote application says about itself to its platform.

``Health`` holds the state of the process, and ``ProbeServer`` answers for it
over HTTP: ``/live`` is 200 while the platform must leave the process alone,
``/ready`` is 200 while the application serves. A 503 has no body: the reason is
in the log of the process.

A thread serves the answers, thus they arrive also while the event loop is
blocked. The event loop writes a heartbeat every second, and ``/live`` says 503
when it stops. Code in C that keeps the GIL stops the thread too: the platform
then gets no answer at all.
"""

from __future__ import annotations

import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer

__all__ = ["Health", "ProbeServer"]

#: Seconds between two heartbeats of the event loop.
HEARTBEAT_INTERVAL = 1.0

#: Seconds without a heartbeat after which the event loop is blocked.
HEARTBEAT_LIMIT = 15.0


class Health:
    """The state of the process, written by the event loop and read by a thread.

    ``startup_timeout`` is how many seconds the construction of the application
    can take, and then how many its shutdown can.
    """

    def __init__(self, startup_timeout: float) -> None:
        self.startup_timeout = startup_timeout
        self._beat = time.monotonic()
        self._building = False
        self._serving = False
        self._deadline: float | None = None

    @property
    def live(self) -> bool:
        """Whether the platform must leave this process alone.

        The construction may block the event loop, up to its deadline. In every
        other state a blocked event loop is not live.
        """
        now = time.monotonic()
        if self._deadline is not None and now > self._deadline:
            return False
        return self._building or now - self._beat <= HEARTBEAT_LIMIT

    @property
    def ready(self) -> bool:
        """Whether the application serves requests now."""
        return self._serving and self.live

    def building(self) -> None:
        """The construction of the application starts."""
        self._deadline = time.monotonic() + self.startup_timeout
        self._building = True

    def serving(self) -> None:
        """The server took the application in charge, and it started."""
        self._beat = time.monotonic()
        self._serving, self._building, self._deadline = True, False, None

    def leaving(self) -> None:
        """The process ends."""
        self._beat = time.monotonic()
        self._deadline = time.monotonic() + self.startup_timeout
        self._serving = self._building = False

    async def beat(self) -> None:
        """Write the heartbeat until cancelled."""
        while True:
            self._beat = time.monotonic()
            await asyncio.sleep(HEARTBEAT_INTERVAL)


class ProbeServer(ThreadingHTTPServer):
    """Answers ``/live`` and ``/ready`` for ``health`` on ``port``, in a thread of its own."""

    def __init__(self, port: int, health: Health) -> None:
        self.health = health
        super().__init__(("", port), ProbeAnswer)
        threading.Thread(target=self.serve_forever, name="kajenn-probes", daemon=True).start()

    def server_bind(self) -> None:
        """Bind without the name of the host: ``HTTPServer`` asks the DNS for it."""
        TCPServer.server_bind(self)
        self.server_name, self.server_port = "", self.server_address[1]


class ProbeAnswer(BaseHTTPRequestHandler):
    """One answer: a status and nothing else."""

    server: ProbeServer
    server_version, sys_version = "kajenn", ""
    timeout = 5

    def do_GET(self) -> None:  # noqa: N802
        """200 or 503 for the two probes, 404 for any other path."""
        health = self.server.health
        answers = {"/live": health.live, "/ready": health.ready}
        self.send_response(404 if self.path not in answers else 200 if answers[self.path] else 503)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Nothing: the platform asks every few seconds."""
