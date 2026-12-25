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

"""What an application finds in ``self.server``, whatever process it runs in.

``ApplicationParent`` holds the services an application uses and that need no
other application, such as the thread pool, the registry of the calls in progress, the
databases, the lifespan and the state. ``BaseServer`` is this plus the dispatch
of the requests to the applications it serves. This module does not import
uvicorn, thus a process that opens no HTTP listener can use it.

``hosted_applications`` are the applications whose hooks this process calls: in
the server all of them, in the process of a remote application that one alone.
What an application may read of the others, ``applications``, belongs to the
class that extends this one.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import TYPE_CHECKING, Any, Callable, Coroutine

from ._event_metrics import EventMetrics
from ._process_metrics import ProcessMetrics
from .db import DbHandlerBase
from .lifespan import RUNNING, STOPPING, Lifespan
from .pool import WorkPool
from .request_registry import RegisteredRequest, RequestRegistry

if TYPE_CHECKING:
    from .application import BaseApplication

__all__ = ["ApplicationParent"]


class ApplicationParent:
    """The parent of an application: the services that ``self.server`` gives it.

    ``max_threads`` is the worker count of the pool, handed to ``WorkPool``
    (``None`` keeps the stdlib default).
    """

    kbus_role: str | None = None
    """``application:<code>`` in the process of a remote application, ``None`` in the server."""

    def __init__(self, *, max_threads: int | None = None) -> None:
        super().__init__()
        self._applications: dict[str, BaseApplication] = {}
        self._databases: dict[str, DbHandlerBase] = {}
        self._db_handlers: dict[type[DbHandlerBase], DbHandlerBase] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pool = WorkPool(self, max_threads=max_threads)
        self._lifespan = Lifespan(self)
        self._registry = RequestRegistry(self)
        self._event_metrics = EventMetrics()
        self._process_metrics = ProcessMetrics(self)
        self._state = RUNNING
        self._leaving = asyncio.Event()
        self.shutdown_mode = STOPPING
        """What ``state`` becomes at the lifespan shutdown when nobody chose first.

        ``STOPPING`` — down dry — unless the trigger declares its exit saves:
        the ``--reload`` launcher sets ``QUITTING`` here. Whoever writes
        ``state`` before the shutdown arrives is left alone.
        """

    @property
    def hosted_applications(self) -> dict[str, BaseApplication]:
        """The applications whose hooks this process calls, by code."""
        return self._applications

    async def hosted_broadcast(
        self,
        method_name: str,
        *args: Any,
        on_error: Callable[[str, Exception], Any] | None = None,
        reverse: bool = False,
        **kwargs: Any,
    ) -> list[tuple[str, Any]]:
        """Call ``method_name`` on every application and collect the answers.

        Every application in ``hosted_applications`` is asked, in every state,
        management application included, for the callable of that hook: in
        registration order, or in reverse order with ``reverse=True``. An
        application that answers none (its class has no ``@broadcast_hook``
        with that name) is skipped; when none answers the result is ``[]``. A
        ``RemoteApplication`` answers with a call to its spawned process. ``args`` and ``kwargs`` reach
        each call. A sync method is called, an async one awaited.

        An application that raises goes to ``on_error(code, exception)``: when
        it returns, the broadcast goes on with the next application; when it
        raises, the broadcast stops and that exception reaches the caller. With
        ``on_error=None`` the first exception reaches the caller at once.

        Returns:
            ``[(code, result)]`` for the applications that answered.
        """
        apps = list(self.hosted_applications.values())
        if reverse:
            apps.reverse()
        answers: list[tuple[str, Any]] = []
        for app in apps:
            method = app._broadcast_callable(method_name)
            if method is None:
                continue
            try:
                if inspect.iscoroutinefunction(method):
                    result = await method(*args, **kwargs)
                else:
                    result = method(*args, **kwargs)
            except Exception as exception:
                if on_error is None:
                    raise
                on_error(app.code, exception)
                continue
            answers.append((app.code, result))
        return answers

    @property
    def databases(self) -> dict[str, DbHandlerBase]:
        """The handler serving each database, by name (``foo``, ``chat:foo``)."""
        return self._databases

    @property
    def db_handlers(self) -> dict[type[DbHandlerBase], DbHandlerBase]:
        """The handler instances by class, one per class, in the order they were built."""
        return self._db_handlers

    @property
    def db_handler_class(self) -> type[DbHandlerBase] | None:
        """The handler class a database added without one gets: none at the base."""
        return None

    def add_database(
        self, name: str, params: dict[str, Any], handler_class: type[DbHandlerBase] | None = None
    ) -> None:
        """Mount database ``name`` with its ``params`` through its handler.

        ``name`` follows the owner rule (``foo`` server, ``chat:foo`` the
        application ``chat``). ``handler_class`` defaults to
        ``db_handler_class``; the first database of a class builds its handler,
        ``handler_class(server)``, and the next ones reuse it. A claimed name
        and a database with no handler class raise ``ValueError``.
        """
        if name in self.databases:
            raise ValueError(f"database already registered: {name}")
        handler_class = handler_class or self.db_handler_class
        if handler_class is None:
            raise ValueError(f"database {name!r} has no handler_class")
        handler = self.db_handlers.get(handler_class)
        if handler is None:
            handler = self.db_handlers[handler_class] = handler_class(self)
        handler.add_database(name, params)
        self.databases[name] = handler

    def database_handler(self, name: str, capability: str) -> Any:
        """The handler of database ``name``, refused unless it offers ``capability``.

        Typed ``Any``: the optional operations (``migration_plan``, ``migrate``)
        are not on ``DbHandlerBase``; ``capabilities`` says which one is there.
        An unknown name raises ``LookupError``; a handler without the
        capability raises ``ValueError``.
        """
        handler = self.databases.get(name)
        if handler is None:
            raise LookupError(f"no database registered as {name!r}")
        if capability not in handler.capabilities:
            raise ValueError(
                f"database {name!r}: {type(handler).__name__} does not offer {capability}"
            )
        return handler

    def take_database(self, name: str) -> Any:
        """The object database ``name`` gives the current call, taken once per call.

        The first take of a call queues ``release_databases`` as the call's
        async cleanup; it goes to the pool only when something is still taken
        (``route_cleanup`` has already released a sync handler's). An unknown
        name raises ``LookupError``; a take outside a registered call raises
        ``RuntimeError``.
        """
        call = self.requests.current
        if call is None:
            raise RuntimeError(f"database {name!r} taken outside a registered call")
        taken = call.databases
        if name in taken:
            return taken[name]
        handler = self.databases.get(name)
        if handler is None:
            raise LookupError(f"no database registered as {name!r}")
        if not taken:

            async def release() -> None:
                if call.databases:
                    await self.run_sync(self.release_databases, call)

            call.add_cleanup(release)
        taken[name] = handler.take(name, call)
        return taken[name]

    def release_databases(self, call: RegisteredRequest) -> None:
        """Release, on the calling thread, every handler ``call`` took from.

        Each handler's ``release`` runs once, a raise logged without stopping
        the next; then the call's takes are forgotten, so a later take opens
        anew. The core calls it on a pool thread: from ``route_cleanup`` after a
        sync handler, and from the cleanup ``take_database`` queued.
        """
        for handler in dict.fromkeys(self.databases[name] for name in call.databases):
            try:
                handler.release(call)
            except Exception:
                logging.getLogger(__name__).exception("Database release by %r failed", handler)
        call.databases.clear()

    @property
    def lifespan(self) -> Lifespan:
        """The ``Lifespan`` handler managing this server's startup/shutdown."""
        return self._lifespan

    @property
    def pool(self) -> WorkPool:
        """The server's single thread pool for blocking (sync) handlers."""
        return self._pool

    @property
    def requests(self) -> RequestRegistry:
        """The registry of in-flight requests and the current one."""
        return self._registry

    @property
    def event_metrics(self) -> EventMetrics:
        """The credential check, WSX message and websocket connection families."""
        return self._event_metrics

    @property
    def process_metrics(self) -> ProcessMetrics:
        """The families of this process: build, process, pool, tasks, scheduler, startup."""
        return self._process_metrics

    async def run_sync(self, fn: Callable[..., Any], *args: Any) -> Any:
        """Dispatch blocking ``fn`` onto the pool (the app-side sync protocol).

        Apps call ``self.server.run_sync(...)`` for blocking work so it runs
        off the event loop; async handlers simply stay on the loop and never
        touch the pool. The loop it is called on is the one ``run_on_loop``
        hands coroutines back to.
        """
        self._loop = asyncio.get_running_loop()
        return await self.pool.run(fn, *args)

    def run_on_loop(self, coro: Coroutine[Any, Any, Any]) -> Any:
        """Run ``coro`` on the server loop from a pool thread and return its result.

        The mirror of ``run_sync``: a sync handler that needs a coroutine
        blocks its pool thread until the loop has run it. Called on the loop
        thread it would wait on itself forever, so it closes ``coro`` and
        raises ``RuntimeError``.
        """
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            loop = self._loop
            if loop is None:
                coro.close()
                raise RuntimeError("run_on_loop before the server loop is known: no run_sync ran yet")
            return asyncio.run_coroutine_threadsafe(coro, loop).result()
        coro.close()
        raise RuntimeError("run_on_loop called on the loop thread: await the coroutine instead")

    async def authenticate(self, scope: Any) -> Any:
        """Base answer: nobody (``None``). Auth capabilities override this."""
        return None

    def session(self, scope: Any) -> Any:
        """Base answer: none (``None``). Session capabilities override this."""
        return None

    def get_middleware(self, middleware_class: type) -> Any:
        """Base answer: none (``None``). The middleware capability overrides this."""
        return None

    @property
    def state(self) -> str:
        """``RUNNING``, ``QUITTING`` or ``STOPPING`` — read by the entry point."""
        return self._state

    @state.setter
    def state(self, state: str) -> None:
        """Write the state, and set ``leaving`` the moment it is no longer RUNNING."""
        self._state = state
        if state != RUNNING:
            self._leaving.set()

    @property
    def leaving(self) -> asyncio.Event:
        """Set once the state has left RUNNING, and never cleared again.

        What an endless response watches: the state alone says nothing to
        somebody parked on a queue, and at the signal there are seconds, not
        minutes, before uvicorn cancels whoever is still there.
        """
        return self._leaving

    def start_leaving(self) -> None:
        """Turn the state to ``shutdown_mode``; a state somebody chose is left alone."""
        if self.state == RUNNING:
            self.state = self.shutdown_mode

    async def get_until_leaving(self, queue: asyncio.Queue[Any]) -> Any | None:
        """The queue's next item, or ``None`` as soon as the server starts leaving.

        The way a source of an endless response reads its feed: whichever of the
        two comes first wins and the other is cancelled, so nothing is left
        pending behind the caller.
        """
        item = asyncio.ensure_future(queue.get())
        leaving = asyncio.ensure_future(self._leaving.wait())
        try:
            await asyncio.wait({item, leaving}, return_when=asyncio.FIRST_COMPLETED)
            return item.result() if item.done() else None
        finally:
            for pending in (item, leaving):
                pending.cancel()
