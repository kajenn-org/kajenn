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

"""ASGI lifespan protocol: ordered startup, reverse shutdown, error isolation.

``Lifespan`` is constructed with the server it manages (dual parent-child:
``self.server``, SPECIFICATION.md §4). On ``lifespan.startup`` it runs
``on_startup`` of the applications already enabled in registration order, and
starts the activation of every application registered disabled in a task the
startup does not wait for (``on_startup``, then ``server.application_ready``);
on ``lifespan.shutdown`` it cancels the activations still pending and runs
``on_shutdown`` in REVERSE order, through ``server.applications_broadcast``. Hooks may
be sync or async, detected with ``inspect.iscoroutinefunction`` at call time.
The server's database handlers bracket the hooks: each handler's ``open()``
runs before the first ``on_startup``, its ``close()`` after the last
``on_shutdown`` — before the server tears its pool down.

A hook that raises is logged and the sequence CONTINUES: one app's error
never blocks the others, and uvicorn always receives the matching
``.complete`` message — app errors are isolated, never abort the protocol.
``FatalBootError`` is the ONE exception to that isolation: a failure of the
server itself (a database handler that does not open, an enabled
application's ``on_startup`` raising it) stops the startup and uvicorn
receives ``lifespan.startup.failed``, so the server exits instead of running
without what the step was there to build — unless the server was built with
``abort_on_fatal_boot_error=False``: then the startup goes on with the public
part closed and only the management application answers. In the activation of
an application registered disabled it is an ordinary error.

**The server's lifecycle states live here** — the lifespan is the lifecycle.
``RUNNING`` takes new requests in charge; anything else refuses them with 503.
Under a signal the state has already turned when the shutdown arrives here
(``UvicornServer.handle_exit``, ``server.py``); the shutdown is where it turns
for everybody else, and BEFORE any application's hook runs the server stops
accepting — ``QUITTING`` when whoever triggered the shutdown chose to save
(``shutdown_mode``, which the ``--reload`` launcher sets), ``STOPPING``
otherwise — and the in-flight requests are drained, bounded by
``SHUTDOWN_DRAIN_TIMEOUT_SECONDS``. Only then do the hooks run, in reverse
order: each application saves AFTER nothing new can arrive and nothing old is
still being served. A state somebody already set is respected: whoever writes
``state`` before the shutdown reaches here decides.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import TYPE_CHECKING, Iterable

if TYPE_CHECKING:
    from .application import BaseApplication
    from .db import DbHandlerBase
    from .application_parent import ApplicationParent
    from .types import Receive, Scope, Send

RUNNING = "running"
"""The server takes new requests in charge. Any other state refuses them."""

QUITTING = "quitting"
"""The server is leaving and saving what it holds."""

STOPPING = "stopping"
"""The server is leaving without saving."""

#: How long the shutdown waits for the in-flight requests before proceeding
#: without them, in seconds. What is still in flight past it is counted in the
#: log and left behind: the shutdown sequence goes on without it.
SHUTDOWN_DRAIN_TIMEOUT_SECONDS = 10.0

__all__ = [
    "QUITTING",
    "RUNNING",
    "SHUTDOWN_DRAIN_TIMEOUT_SECONDS",
    "STOPPING",
    "FatalBootError",
    "Lifespan",
]


class FatalBootError(Exception):
    """Raised by an ``on_startup`` hook to declare its failure fatal to the server.

    It counts for an application already enabled when the startup runs its hook;
    in the activation of an application registered disabled it is an ordinary
    error. It is the one exception ``_run_hook`` does not swallow: the startup
    stops at the app that raised it and ``Lifespan.__call__`` answers
    ``lifespan.startup.failed`` (message = the exception text) instead of
    ``.complete``, so uvicorn exits. On shutdown the broadcast's ``on_error``
    (``_shutdown_failed``) logs it like any other error and the sequence goes
    on: nothing may abort the shutdown sequence.
    """


class Lifespan:
    """ASGI lifespan handler, held by the server as a dual parent-child."""

    def __init__(self, server: ApplicationParent) -> None:
        self.server = server
        self._logger = logging.getLogger(__name__)
        self._activations: set[asyncio.Task[None]] = set()
        self._started = False
        self._failed_startups: set[str] = set()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:  # noqa: ARG002
        """Drive the ASGI lifespan protocol: startup then shutdown, both acked.

        A ``FatalBootError`` out of the startup is the one unacked road: the
        answer is ``lifespan.startup.failed`` and the protocol ends there. A
        startup that completes sets its duration in ``server.process_metrics``.
        """
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                began = time.perf_counter()
                try:
                    await self.startup()
                except FatalBootError as fatal:
                    await send({"type": "lifespan.startup.failed", "message": str(fatal)})
                    return
                self.server.process_metrics.record_startup(time.perf_counter() - began)
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await self.shutdown()
                await send({"type": "lifespan.shutdown.complete"})
                return

    async def startup(self) -> None:
        """Open the database handlers, then start every application.

        A handler whose ``open`` raises is a ``FatalBootError``. With the
        server's ``abort_on_fatal_boot_error`` (the default) the startup stops
        there and the handlers already opened are closed before the error
        reaches ``__call__``; without it the error is logged, the server closes
        its public part and the startup goes on, and the error is counted in
        ``server.event_metrics``.

        Every application then receives ``plugin_configuration`` through
        ``hosted_broadcast``, before any ``on_startup``: no request is
        answered on a route before the installation's plugin options are on
        it. A hook that raises is logged and the next application is called.

        An application already enabled runs ``on_startup`` here, in
        registration order, and a ``FatalBootError`` it raises stops the
        startup as above. An application registered disabled is activated in
        a task of its own that the startup does not wait for: ``on_startup``,
        then ``server.application_ready``. Until then it answers 503.
        """
        opened: list[DbHandlerBase] = []
        try:
            for handler in self.server.db_handlers.values():
                try:
                    await handler.open()
                except Exception as failure:
                    raise FatalBootError(
                        f"{type(handler).__name__}.open failed: {failure}"
                    ) from failure
                opened.append(handler)
        except FatalBootError:
            if self.server.abort_on_fatal_boot_error:
                await self._close_handlers(opened)
                raise
            self._logger.exception("Fatal boot error: the server stays up for management only")
            self.server.event_metrics.record_fatal_boot_error()
            self.server.close_public()
        await self.server.hosted_broadcast(
            "plugin_configuration", on_error=self._plugin_configuration_failed)
        try:
            for app in self._apps():
                if self.server.is_enabled(app.code):
                    await self._run_hook(app)
                else:
                    self.start_activation(app)
        except FatalBootError:
            await self._close_handlers(opened)
            raise
        self._started = True

    def _plugin_configuration_failed(self, code: str, failure: Exception) -> None:
        """Log the ``plugin_configuration`` hook of ``code`` that raised."""
        self._logger.error("application %r: plugin_configuration raised: %r", code, failure)

    def start_activation(self, app: BaseApplication) -> None:
        """Activate ``app`` in a task of its own, cancelled if the server shuts down first."""
        task = asyncio.create_task(self.activate(app))
        self._activations.add(task)
        task.add_done_callback(self._activations.discard)

    async def activate(self, app: BaseApplication) -> None:
        """Run ``app``'s ``on_startup``, then tell the server it is ready.

        A hook that raises leaves the application disabled: the error is
        logged and no ready is sent. An application that gives up says so
        itself, with ``server.application_failed``. A ``FatalBootError`` here
        is an ordinary error: a failure of one application is not a failure
        of the server. An application removed while its hook ran sends no
        ready.
        """
        handler = app.on_startup
        try:
            if inspect.iscoroutinefunction(handler):
                await handler()
            else:
                handler()
        except Exception:
            self._logger.exception("%s.on_startup raised: the application stays disabled",
                                   type(app).__name__)
            return
        if self.server.hosted_applications.get(app.code) is app:
            await self.server.application_ready(app)

    @property
    def failed_startups(self) -> set[str]:
        """The codes of the applications whose ``on_startup`` raised in ``startup``."""
        return self._failed_startups

    @property
    def started(self) -> bool:
        """Whether ``lifespan.startup`` ran: an application added now is activated at once."""
        return self._started

    async def shutdown(self) -> None:
        """Stop accepting, drain what is in flight, THEN run the hooks in reverse.

        The state turns first — ``start_leaving``: to ``shutdown_mode`` when it
        is still ``RUNNING``, untouched when somebody already chose, which under
        a signal is the normal case since ``UvicornServer`` turned it there — so
        no application saves while new work can still arrive. The drain is bounded:
        past ``SHUTDOWN_DRAIN_TIMEOUT_SECONDS`` the count still in flight goes in
        the log and the sequence proceeds — the hooks are never held behind a
        request that does not end. After the hooks each database handler is
        closed; a ``close`` that raises is logged and the next one still runs.
        """
        self.server.start_leaving()
        pending = list(self._activations)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        still_in_flight = await self.server.requests.await_drain(SHUTDOWN_DRAIN_TIMEOUT_SECONDS)
        if still_in_flight:
            self._logger.warning(
                "Shutdown: %s request(s) still in flight after %.1fs — proceeding",
                still_in_flight,
                SHUTDOWN_DRAIN_TIMEOUT_SECONDS,
            )
        await self.server.hosted_broadcast(
            "on_shutdown", reverse=True, on_error=self._shutdown_failed)
        await self._close_handlers(self.server.db_handlers.values())

    async def _close_handlers(self, handlers: Iterable[DbHandlerBase]) -> None:
        """Close each handler; a ``close`` that raises is logged and the next one runs."""
        for handler in handlers:
            try:
                await handler.close()
            except Exception:
                self._logger.exception("%s.close raised", type(handler).__name__)

    def _apps(self) -> list[BaseApplication]:
        """The server's applications, in registration order."""
        return list(self.server.hosted_applications.values())

    async def _run_hook(self, app: BaseApplication) -> None:
        """Call ``app.on_startup``; a raise is logged and kept, the sequence continues.

        ``FatalBootError`` propagates instead — the hook declared the server
        must not start.
        """
        handler = app.on_startup
        try:
            if inspect.iscoroutinefunction(handler):
                await handler()
            else:
                handler()
        except FatalBootError:
            raise
        except Exception:
            self._failed_startups.add(app.code)
            self._logger.exception("%s.on_startup raised", type(app).__name__)

    def _shutdown_failed(self, code: str, exception: Exception) -> None:
        """The ``on_error`` of the shutdown broadcast: log, and let the next application run.

        ``FatalBootError`` is an ordinary error here: nothing may abort the
        shutdown sequence.
        """
        self._logger.error("%s.on_shutdown raised", type(self.server.hosted_applications[code]).__name__,
                           exc_info=exception)
