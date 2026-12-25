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

"""The base server: the applications it serves, ASGI dispatch, uvicorn boot.

``BaseServer`` is the common substrate of every server (SPECIFICATION.md §4,
D2): it is composed with its applications (``applications=`` kwarg, a list)
and keeps them in a dict keyed by each app's ``code``, plus a private index by
``mount`` — the one demux mechanism of D3. The set of applications is fixed at
construction; registration is internal. At the base,
``authenticate()`` answers nobody (``None``) and ``session()`` answers none
(``None``). It owns exactly one thread pool (D2): ``run_sync()`` dispatches a
blocking handler onto it via ``loop.run_in_executor`` while async handlers stay
on the loop; the pool is provisioned lazily on first use and torn down at
shutdown.

As an ASGI callable, ``__call__`` dispatches on the scope type: ``http`` runs
the D3 demux — a well-known path (``/.well-known/...``, ``/robots.txt``,
``/favicon.ico``) goes to the application that declared it in its
``well_known`` dict, and answers 404 "unimplemented well-known URL" when none
did; any other first path segment starting with a dot is hidden and answers
404 on the spot; else the app mounted on that segment, with the segment stripped; else the app on the site
root with the full path; else a 307 from ``/`` to the declared ``default``;
else 404 — ``websocket`` runs
``on_websocket``,
whose DEFAULT is the empty socket of D7 (accepts nothing, closes cleanly with
code 1000); ``lifespan`` runs the ``Lifespan`` handler (ordered startup,
reverse shutdown, error isolation). ``applications_broadcast`` calls one
``@broadcast_hook`` method on every application and collects the answers;
the shutdown runs ``on_shutdown`` through it. Each http dispatch is registered in the
``RequestRegistry`` (``requests``) for the span of the request — the current
request and the in-flight picture. ``serve()`` boots uvicorn programmatically.

The server also holds the mounted databases (``databases``, name → handler):
one ``DbHandlerBase`` per handler class, fed by ``add_database``. A call takes
each name at most once (``take_database``, the answer kept on the call's
``RegisteredRequest``) and the first take queues the release of everything the
call took as an async cleanup, run on a pool thread (``release_databases``).

Cooperative init (D16): peels its own kwargs (``applications``,
``max_threads``) and, as the end of the chain, raises ``TypeError`` naming any
leftover kwargs. Mixins go BEFORE ``BaseServer`` in the MRO.

Ownership channel (one direction): registering an application assigns
``app.server = self``; the app-side setter enforces exactly-once.

**The server learns it is leaving at the signal.** ``serve()`` boots
``UvicornServer``, which owns the SIGINT/SIGTERM handlers: the first signal
turns ``state`` to ``shutdown_mode`` and only then raises uvicorn's own exit
flag, so uvicorn's three steps — close the listeners, wait
``shutdown_timeout_seconds``, send ``lifespan.shutdown`` — all run over a
server that already refuses new work. Whatever the state turn makes true,
``leaving`` (an ``asyncio.Event``) makes awaitable: an endless response races
its source against it through ``get_until_leaving`` and ends by itself instead
of being cancelled when the grace runs out. Under uvicorn's own ``--reload``
the child process builds no ``UvicornServer``, so there the ordered shutdown is
not guaranteed.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import TYPE_CHECKING, Any, Callable, Coroutine, Iterable

import uvicorn

from .application import BaseApplication
from .db import DbHandlerBase
from .exceptions import HTTPException
from ._event_metrics import EventMetrics
from ._http_metrics import ROUTE_SCOPE_KEY, CountedExchange, HttpMetrics
from ._process_metrics import ProcessMetrics
from .lifespan import QUITTING, RUNNING, STOPPING, Lifespan
from .pool import WorkPool
from .request_registry import RegisteredRequest, RequestRegistry
from .response import Response
from .spa_transport import serve_session_websocket
from .websocket import WebSocket, WebSocketRegistry
from .well_known import HIDDEN_SEGMENT_PREFIX, WELL_KNOWN_PATTERN
from .wsx_payload import SerializedWsxPayload
from .wsx import WsxConnection, WsxEnvelope

if TYPE_CHECKING:
    from types import FrameType

    from .types import ASGIApp, Receive, Scope, Send

REFUSED_RETRY_AFTER_SECONDS = 5
"""The seconds a refused request is told to come back in."""

WEBSOCKET_MAX_CONCURRENT = 16
"""How many messages of ONE websocket connection may be served at once.

The ceiling is what keeps a client that floods from sinking the server. The
``websocket(max_concurrent=...)`` option overrides it per server.
"""

SHUTDOWN_TIMEOUT_SECONDS = 5.0

#: The states of a registered application, and why a disabled one is.
ENABLED = "enabled"
DISABLED = "disabled"
MOUNTING = "mounting"
SWITCHED_OFF = "switched_off"
REMOVING = "removing"

logger = logging.getLogger(__name__)
"""How long uvicorn waits for open connections at shutdown before cancelling them.

The ``shutdown_timeout_seconds`` kwarg overrides it per server.
"""

__all__ = [
    "QUITTING",
    "REFUSED_RETRY_AFTER_SECONDS",
    "RUNNING",
    "SHUTDOWN_TIMEOUT_SECONDS",
    "STOPPING",
    "WEBSOCKET_MAX_CONCURRENT",
    "BaseServer",
    "UvicornServer",
]


class UvicornServer(uvicorn.Server):
    """uvicorn's server, with the signal handlers owned by the server it serves.

    Bound to the ``BaseServer`` it runs (dual relationship:
    ``self.base_server``). ``handle_exit`` is what the C-level signal handler
    calls: the state turns FIRST — which is the whole point, uvicorn sends the
    lifespan shutdown only after the graceful wait — and uvicorn's own
    ``handle_exit`` then raises the exit flag (or, on a second SIGINT, the
    force flag) exactly as it would have.
    """

    def __init__(self, base_server: BaseServer, config: uvicorn.Config) -> None:
        super().__init__(config)
        self.base_server = base_server

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        """Turn the served server's state, then let uvicorn start its shutdown."""
        self.base_server.start_leaving()
        super().handle_exit(sig, frame)


class BaseServer:
    """Base server owning the applications it was composed with.

    Constructor kwargs peeled here: ``applications`` — the applications this
    server serves — ``default`` — the ``code`` of the application ``/``
    redirects to when nothing answers the root (an unknown code raises
    ``ValueError``) — ``max_threads`` — the pool's worker count, handed to
    ``WorkPool`` (``None`` keeps the stdlib default) — ``websocket`` — the
    websocket options, ``{"origins": [...], "max_concurrent": 16}`` — and
    ``shutdown_timeout_seconds`` — how long uvicorn waits for open connections
    to finish before it cancels them at shutdown (5.0) — and ``debug`` — a
    flag or a string the applications read as ``server.debug`` (``False``).
    Without a bound, one
    endless response — an SSE stream a client never closes — holds the server
    for ever and the lifespan shutdown never runs.
    """

    def __init__(self, **kwargs: Any) -> None:
        applications: Iterable[BaseApplication] = kwargs.pop("applications", ())
        default: str | None = kwargs.pop("default", None)
        max_threads: int | None = kwargs.pop("max_threads", None)
        debug: bool | str = kwargs.pop("debug", False)
        abort_on_fatal: bool = kwargs.pop("abort_on_fatal_boot_error", True)
        websocket: dict[str, Any] = kwargs.pop("websocket", None) or {}
        shutdown_timeout: float = float(
            kwargs.pop("shutdown_timeout_seconds", None) or SHUTDOWN_TIMEOUT_SECONDS
        )
        if kwargs:
            unexpected = ", ".join(sorted(kwargs))
            raise TypeError(
                f"{type(self).__name__}.__init__() got unexpected keyword arguments: {unexpected}"
            )
        super().__init__()
        self._applications: dict[str, BaseApplication] = {}
        self._by_mount: dict[str, BaseApplication] = {}
        self._enabled: set[str] = set()
        self._disabled: dict[str, str] = {}
        self._public_closed = False
        self.abort_on_fatal_boot_error = abort_on_fatal
        """What a ``FatalBootError`` of the startup does.

        ``True`` (the default) ends the process: the lifespan answers
        ``lifespan.startup.failed``. ``False`` keeps the server up for its
        management application only: every other application answers 503 and
        the server reports itself not ready.
        """
        self._well_known_routes: dict[str, tuple[BaseApplication, str]] = {}
        self._default_well_known_routes: dict[str, tuple[BaseApplication, str]] = {}
        self._databases: dict[str, DbHandlerBase] = {}
        self._db_handlers: dict[type[DbHandlerBase], DbHandlerBase] = {}
        self._uvicorn: UvicornServer | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pool = WorkPool(self, max_threads=max_threads)
        self._lifespan = Lifespan(self)
        self._registry = RequestRegistry(self)
        self._http_metrics = HttpMetrics()
        self._event_metrics = EventMetrics()
        self._process_metrics = ProcessMetrics(self)
        self._websockets = WebSocketRegistry()
        self._websocket_origins: list[str] = list(websocket.get("origins") or [])
        self._websocket_max_concurrent: int = int(
            websocket.get("max_concurrent") or WEBSOCKET_MAX_CONCURRENT
        )
        self._shutdown_timeout_seconds = shutdown_timeout
        self._state = RUNNING
        self._leaving = asyncio.Event()
        self.shutdown_mode = STOPPING
        """What ``state`` becomes at the lifespan shutdown when nobody chose first.

        ``STOPPING`` — down dry — unless the trigger declares its exit saves:
        the ``--reload`` launcher sets ``QUITTING`` here. Whoever writes
        ``state`` before the shutdown arrives is left alone.
        """
        self.debug = debug
        """The declared usage mode: False, True, or the parameters it was given.

        A flag and nothing else: the core branches on it nowhere. It is there
        for whoever reads it — extra middleware, extra checks — to behave
        differently knowing the server runs in debug.
        """
        for app in applications:
            self.register_application(app)
        self._default = default
        if default is not None and default not in self.applications:
            raise ValueError(f"default names no served application: {default!r}")

    @property
    def applications(self) -> dict[str, BaseApplication]:
        """The served applications keyed by their ``code``."""
        return self._applications

    @property
    def root_application(self) -> BaseApplication | None:
        """The application on the site root (``mount == ""``), ``None`` if there is none.

        It answers ``/`` and every path no other mount claims. A server of
        mounts only has none: then ``/`` redirects to the ``default`` if one is
        declared, and an unclaimed path is a 404.
        """
        return self.application_at("")

    @property
    def default_application(self) -> BaseApplication | None:
        """The application ``/`` redirects to, ``None`` if no ``default`` was declared.

        It elects nothing: the redirect is the whole of its meaning, and it is
        only consulted when no application answers the root.
        """
        return self.applications[self._default] if self._default is not None else None

    def application_at(self, mount: str) -> BaseApplication | None:
        """The application answering under the URL prefix ``mount`` (``None`` if none)."""
        return self._by_mount.get(mount)

    @property
    def well_known_routes(self) -> dict[str, tuple[BaseApplication, str]]:
        """The declared well-known paths, each with its application and route."""
        return self._well_known_routes

    @property
    def default_well_known_routes(self) -> dict[str, tuple[BaseApplication, str]]:
        """The default well-known paths, each with its application and route.

        A default answers a path only when ``well_known_routes`` has none.
        """
        return self._default_well_known_routes

    def register_application(self, app: BaseApplication) -> None:
        """Register ``app`` under its ``code`` and its ``mount``.

        Assigns the ownership channel (``app.server = self``), then indexes the
        well-known paths the app answers (``active_well_known()`` and
        ``active_default_well_known()``, read after the assignment so the app
        can read its configuration). Internal: the
        set of applications is fixed at construction, so the callers are
        ``__init__`` and the composition layers building a server. A claimed
        code, a claimed mount and a well-known path another application holds
        all raise ``ValueError``.
        """
        mount = app.code if app.mount is None else app.mount
        if app.code in self.applications:
            raise ValueError(f"application code already claimed: {app.code}")
        if mount in self._by_mount:
            raise ValueError(f"mount already claimed: {mount!r}")
        app.server = self
        self.claim_well_known(app, app.active_well_known(), app.active_default_well_known())
        self.applications[app.code] = app
        self._by_mount[mount] = app
        if self.starts_enabled(app):
            self._enabled.add(app.code)
        else:
            self._disabled[app.code] = MOUNTING

    async def applications_broadcast(
        self,
        method_name: str,
        *args: Any,
        on_error: Callable[[str, Exception], Any] | None = None,
        reverse: bool = False,
        **kwargs: Any,
    ) -> list[tuple[str, Any]]:
        """Call ``method_name`` on every application and collect the answers.

        Every application in ``applications`` is asked, in every state,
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
        apps = list(self.applications.values())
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

    def starts_enabled(self, app: BaseApplication) -> bool:
        """Whether ``app`` answers as soon as it is registered.

        On the base server every application does: it has no management
        application to receive a ``ready``. A composition that has one
        registers its applications disabled until they send it.
        """
        return True

    def is_management(self, app: BaseApplication) -> bool:
        """Whether ``app`` is the management application: none on the base server."""
        return False

    def is_enabled(self, code: str) -> bool:
        """Whether the application ``code`` answers its requests."""
        return code in self._enabled

    def enable_application(self, code: str) -> None:
        """Make the application ``code`` answer.

        ``LookupError`` when no application has that code; ``ValueError`` when
        it is being removed.
        """
        if code not in self.applications:
            raise LookupError(f"no application with code {code!r}")
        if self._disabled.get(code) == REMOVING:
            raise ValueError(f"application {code!r} is being removed")
        self._disabled.pop(code, None)
        self._enabled.add(code)

    def disable_application(self, code: str, reason: str = SWITCHED_OFF) -> None:
        """Make the application ``code`` answer 503; its instance stays registered.

        ``reason`` is ``SWITCHED_OFF`` (the default) or ``REMOVING``: both
        answer 503 without ``Retry-After``; ``MOUNTING``, for an application
        that starts again, answers 503 with it. ``LookupError`` when no application
        has that code; ``ValueError`` for the management application, which is
        never disabled.
        """
        app = self.applications.get(code)
        if app is None:
            raise LookupError(f"no application with code {code!r}")
        if self.is_management(app):
            raise ValueError(f"application {code!r} is the management application")
        self._enabled.discard(code)
        self._disabled[code] = reason

    def application_state(self, code: str) -> tuple[str, str | None]:
        """``("enabled", None)`` or ``("disabled", reason)`` for the application ``code``."""
        if code in self._enabled:
            return ENABLED, None
        return DISABLED, self._disabled.get(code)

    async def remove_application(self, code: str, *, failed: bool = False) -> None:
        """Take the application ``code`` away from a running server.

        It is disabled first (503 without ``Retry-After``), then its
        ``on_remove`` runs and is awaited, then it is unregistered: its mount,
        its code and its well-known paths are free and the mount answers 404.
        ``failed`` says the application gave up: when it is ``mandatory`` the
        server closes its public part. ``LookupError`` and ``ValueError`` as
        ``disable_application``.
        """
        self.disable_application(code, REMOVING)
        app = self.applications[code]
        handler = app.on_remove
        try:
            if inspect.iscoroutinefunction(handler):
                await handler()
            else:
                handler()
        except Exception:
            logger.exception("%s.on_remove raised", type(app).__name__)
        await self.unregister_application(app)
        if failed and app.mandatory:
            logger.error("mandatory application %r failed: only the management "
                         "application answers", code)
            self.close_public()

    async def unregister_application(self, app: BaseApplication) -> None:
        """Drop ``app`` from the code, mount and well-known tables."""
        mount = app.code if app.mount is None else app.mount
        self.claim_well_known(app, {}, {})
        del self.applications[app.code]
        del self._by_mount[mount]
        self._enabled.discard(app.code)
        self._disabled.pop(app.code, None)

    async def application_failed(self, app: BaseApplication) -> None:
        """``app`` gives up: it is removed as a failed application.

        Called by the application itself, when it stops retrying what it
        needs. A composition with a management application overrides this to
        send ``remove`` to it instead.
        """
        await self.remove_application(app.code, failed=True)

    async def application_ready(self, app: BaseApplication) -> None:
        """``app`` finished its activation: enable it.

        A composition with a management application overrides this to send
        the signal to it instead.
        """
        self.enable_application(app.code)

    @property
    def public_closed(self) -> bool:
        """Whether only the management application answers (a fatal boot kept the server up)."""
        return self._public_closed

    def answers_when_public_closed(self, app: BaseApplication) -> bool:
        """Whether ``app`` keeps answering with the public part closed: the management application."""
        return self.is_management(app)

    def close_public(self) -> None:
        """Answer 503 for every application but those of ``answers_when_public_closed``."""
        self._public_closed = True

    def refusal(self, app: BaseApplication) -> Response | None:
        """The 503 ``app`` answers instead of serving, or ``None`` when it serves.

        An application being mounted answers 503 with ``Retry-After``; one
        switched off or being removed answers 503 without it. With the public
        part closed every application but those of
        ``answers_when_public_closed`` answers 503 without it.
        """
        if self._public_closed and not self.answers_when_public_closed(app):
            return Response(content="Service Unavailable", status_code=503,
                            media_type="text/plain")
        if app.code not in self._enabled:
            headers = ({"retry-after": str(REFUSED_RETRY_AFTER_SECONDS)}
                       if self._disabled.get(app.code) == MOUNTING else None)
            return Response(content="Service Unavailable", status_code=503,
                            media_type="text/plain", headers=headers)
        return None

    def claim_well_known(
        self, app: BaseApplication, routes: dict[str, str], defaults: dict[str, str]
    ) -> None:
        """Make ``routes`` and ``defaults`` (public path → route) the well-known paths of ``app``.

        A declared path another application declares, and a default path
        another application gives as default, raise ``ValueError`` naming the
        path and both application codes, and nothing changes. A declared path
        and a default of another application never conflict: the declared one
        answers. Otherwise the paths ``app`` held before are dropped and the
        new ones take their place: ``register_application`` calls it once per
        application, the KajennBus again for an external application each time
        its process joins.
        """
        for index, paths, kind in (
            (self._well_known_routes, routes, "declared"),
            (self._default_well_known_routes, defaults, "given as default"),
        ):
            for path in paths:
                holder = index.get(path)
                if holder is not None and holder[0] is not app:
                    raise ValueError(
                        f"well-known path {path!r} {kind} by both "
                        f"{holder[0].code!r} and {app.code!r}"
                    )
        for index, paths in (
            (self._well_known_routes, routes),
            (self._default_well_known_routes, defaults),
        ):
            for path in [path for path, (owner, _) in index.items() if owner is app]:
                del index[path]
            for path, route in paths.items():
                index[path] = (app, route)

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
    def http_metrics(self) -> HttpMetrics:
        """The HTTP request families, counted by ``_serve_http``."""
        return self._http_metrics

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
    def websockets(self) -> WebSocketRegistry:
        """The live websockets, and which one each page speaks on."""
        return self._websockets

    async def send_message(self, page_id: str, path: str, data: Any = None) -> bool:
        """Write one message of the server's own onto the socket a page speaks on.

        Args:
            page_id: the page to address.
            path: what the client routes the message on, the way this server
                routes what the client sends.
            data: the payload, as a Python value.

        Returns:
            ``True`` when the message was written to a socket, ``False`` when
            that page speaks on none or its socket is already closed.

        The message has the shape of a request and carries NO ``id``: it is not
        an answer, and nobody answers it — a page that wants to reply sends an
        rpc of its own, on the ``reply_path`` it asked for or on a path of its
        choosing. DELIVERED means written to the socket, never executed by the
        page: nothing here waits for anything.
        """
        socket = self.websockets.get_page_socket(page_id)
        if socket is None or not socket.connected:
            return False
        envelope = WsxEnvelope(method="WSK", path=path, data=data, page_id=page_id)
        await socket.send_text(envelope.encode())
        return True

    async def send_serialized_message(
        self, page_id: str, path: str, payload: SerializedWsxPayload
    ) -> bool:
        """Forward an explicitly serialized application value to its page."""
        socket = self.websockets.get_page_socket(page_id)
        if socket is None or not socket.connected:
            return False
        await socket.send_text(WsxEnvelope(method="WSK", path=path,
                                          serialized_data=payload, page_id=page_id).encode())
        return True

    @property
    def websocket_origins(self) -> list[str]:
        """The Origins a handshake may come from; empty means same-origin only."""
        return self._websocket_origins

    @property
    def websocket_max_concurrent(self) -> int:
        """How many messages of ONE connection may be in flight at once."""
        return self._websocket_max_concurrent

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """ASGI entry point: dispatch on the scope type.

        ``http`` runs the D3 demux (registering the request in ``requests`` for
        the span of the dispatch); ``websocket`` runs ``on_websocket`` (the
        empty socket by default); ``lifespan`` runs the ``Lifespan`` handler.
        Any other type is an ASGI protocol error.

        ``state`` is read FIRST: anything but ``RUNNING`` takes nothing new in
        charge, and this branch renders the refusal the way HTTP says it — 503
        and ``Retry-After``. Another transport reads the same state and renders
        its own. Whatever the middleware chain answers by itself never reaches
        here, so it is neither registered nor refused, nor counted in
        ``http_metrics``.
        """
        scope_type = scope["type"]
        if scope_type == "http":
            if self.state != RUNNING:
                await Response(
                    content="Server restarting",
                    status_code=503,
                    media_type="text/plain",
                    headers={"retry-after": str(REFUSED_RETRY_AFTER_SECONDS)},
                )(scope, receive, send)
                return
            item = self.requests.register(scope)
            try:
                await self._serve_http(scope, receive, send)
            finally:
                try:
                    await item.run_cleanups()
                finally:
                    self.requests.unregister(item)
        elif scope_type == "websocket":
            await self.on_websocket(scope, receive, send)
        elif scope_type == "lifespan":
            await self.lifespan(scope, receive, send)
            # The lifespan handler returns once shutdown is acked; tear the
            # pool down here (a no-op unless a sync dispatch provisioned it).
            self.pool.shutdown(wait=True)
        else:
            raise ValueError(f"unsupported ASGI scope type: {scope_type}")

    async def _serve_http(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Demux an http ``scope``, run what answers it, and count it in ``http_metrics``.

        Every request that reaches the demux is counted: an application's
        answer, its 503 refusal, a 404 of the demux, the ``default``
        redirect. The duration runs from before the demux until the answer
        returns. The dispatch goes through ``demux``, so a subclass that
        overrides it changes where a request goes. ``application`` is the
        ``code`` of what ``demux`` returned when it is a ``BaseApplication``,
        ``""`` otherwise (a refusal, a 404, a redirect); ``route`` is what the application
        wrote under ``"kajenn.route"`` in the scope it received, ``""`` when
        nothing was written. An exception raised before the answer started
        sets the status: an ``HTTPException`` its own, any other 500; after
        the start the status sent stays. Any exception that is not an
        ``HTTPException`` also counts in the exceptions counter with its class
        name. Either is raised again unchanged, for the ``ErrorMiddleware``
        to answer.
        """
        started = time.monotonic()
        exchange = CountedExchange(receive, send)
        app, target = self.demux(scope)
        code = app.code if isinstance(app, BaseApplication) else ""
        try:
            await app(target, exchange.receive, exchange.send)
        except HTTPException as answer:
            if not exchange.status:
                exchange.status = str(answer.status)
            raise
        except Exception as failure:
            if not exchange.status:
                exchange.status = "500"
            self.http_metrics.record_exception(code, failure)
            raise
        finally:
            self.http_metrics.record(code, target.get(ROUTE_SCOPE_KEY, ""), scope["method"],
                                     exchange, time.monotonic() - started)

    def demux(self, scope: Scope) -> tuple[ASGIApp, Scope]:
        """D3 demux: pick what answers an http scope, and the scope it receives.

        One rule, four branches: the first path segment matching a mount → that
        app, with the segment stripped from ``path`` (the forwarded path is
        rebuilt from the same remainder used to find the segment, so ``//api/x``
        forwards ``/x``); else the application on the site root, with the full
        path unchanged; else, for ``/`` itself with a ``default`` declared, a
        **307** to that application's mount carrying the query string over;
        else **404**. ``/`` on a server WITH a root application matches its
        empty mount in the first branch, which forwards the same ``/``.

        The well-known paths come first (``demux_well_known``), then the hidden
        ones: any other first segment starting with a dot answers 404 and no
        application is reached — not a mount, not the root application, not
        the ``default`` redirect. The rule is the server's own — always on, no
        middleware, no switch. Any other path is ordinary, the conventional
        probes that are not well-known included (``/sitemap.xml``,
        ``/apple-touch-icon.png``).
        """
        path = scope["path"]
        rest = path.lstrip("/")
        if WELL_KNOWN_PATTERN.match("/" + rest):
            return self.demux_well_known("/" + rest, scope)
        segment, _, remainder = rest.partition("/")
        if segment.startswith(HIDDEN_SEGMENT_PREFIX):
            return Response(content="Not Found", status_code=404, media_type="text/plain"), scope
        app = self.application_at(segment)
        if app is not None:
            refused = self.refusal(app)
            if refused is not None:
                return refused, scope
            sub_scope = dict(scope)
            sub_scope["path"] = "/" + remainder
            return app, sub_scope
        root = self.root_application
        if root is not None:
            return self.refusal(root) or root, scope
        default = self.default_application if not rest else None
        if default is not None:
            return self.redirect_to_default(default, scope), scope
        return Response(content="Not Found", status_code=404, media_type="text/plain"), scope

    def demux_well_known(self, path: str, scope: Scope) -> tuple[ASGIApp, Scope]:
        """What serves a well-known ``path``: its declaring application, else **404**.

        A path in ``well_known_routes``, else in ``default_well_known_routes``,
        goes to its application with
        ``scope["path"]`` set to ``/<route>`` and the rest of the scope, query
        string included, unchanged; an external application is reached through
        its mount like any other request. A path nobody declared answers 404
        "unimplemented well-known URL" and no application is reached, the root
        application included.
        """
        declared = self.well_known_routes.get(path) or self.default_well_known_routes.get(path)
        if declared is None:
            return Response(
                content="unimplemented well-known URL", status_code=404, media_type="text/plain"
            ), scope
        app, route = declared
        refused = self.refusal(app)
        if refused is not None:
            return refused, scope
        sub_scope = dict(scope)
        sub_scope["path"] = "/" + route
        return app, sub_scope

    def redirect_to_default(self, app: BaseApplication, scope: Scope) -> Response:
        """A 307 to ``app``'s mount, preserving the query string.

        307 and not 301/302: the method and the body must survive the hop, so a
        ``POST /`` reaches the default application as a POST.
        """
        location = f"/{app.mount}/"
        query = scope.get("query_string", b"")
        if query:
            location = f"{location}?{query.decode('latin-1')}"
        return Response(status_code=307, headers={"location": location})

    async def on_websocket(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Live one websocket connection: the motor, or the application's own hands.

        One ``WsxConnection`` per socket does the whole thing: it judges
        the handshake, accepts it, turns every message into a request the demux
        routes like any other, and answers the ones that carry an ``id``. The
        connection is registered in ``websockets`` for its whole life.

        The state is judged FIRST, above the demux, for every websocket: a
        server that is not ``RUNNING`` takes no new connection in charge, and
        the handshake is turned away before the accept. The browser sees the
        handshake fail with no readable code — 1013 exists only after an accept,
        and in the raw mode the accept belongs to the application — but the
        state is the machine's business and not the protocol's, exactly as it
        is on the http branch.

        The exception is an application that wants the socket ITSELF: the
        handshake's path names it through the same demux, and if it defines
        ``serve_websocket`` it is handed the raw scope, receive and send, with
        the segment of its mount already taken off the path. Nothing else of the
        motor runs then — no accept, no Origin gate, no registry: an application
        that takes the socket takes all of it, and the core does not half-serve
        a connection it does not hold. It is the admitted mode of the design,
        the one a hosted framework with a websocket protocol of its own reaches
        the server by.

        Every connection handed over is counted in ``event_metrics`` with the
        ``code`` of what ``demux`` returned when it is a ``BaseApplication``
        (``""`` otherwise) and its kind, ``raw`` for ``serve_websocket``, ``wsx`` for ``WsxConnection``:
        one more opened and one more live when the handover starts, one less
        live when it returns. A connection refused above the demux is not
        counted.
        """
        if self.state != RUNNING:
            await WebSocket(scope, receive, send).refuse(1013, "server restarting")
            return
        app, target = self.demux(scope)
        code = app.code if isinstance(app, BaseApplication) else ""
        raw_seam = getattr(app, "serve_websocket", None)
        session_socket = getattr(app, "uses_session_websocket", False)
        if session_socket and target["path"] == "/_wsx":
            raw_seam = None
        kind = "raw" if raw_seam is not None else "wsx"
        self.event_metrics.record_websocket_opened(code, kind)
        try:
            if raw_seam is not None:
                if session_socket:
                    await serve_session_websocket(self, code, raw_seam, target, receive, send)
                else:
                    await raw_seam(target, receive, send)
            else:
                await WsxConnection(self, scope, receive, send).serve()
        finally:
            self.event_metrics.record_websocket_closed(code, kind)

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

    @property
    def shutdown_timeout_seconds(self) -> float:
        """How long uvicorn waits for open connections at shutdown before cancelling them."""
        return self._shutdown_timeout_seconds

    @property
    def uvicorn_server(self) -> UvicornServer | None:
        """The ``UvicornServer`` once ``serve()`` has built it (else ``None``).

        Callers that boot the server in a background thread read the bound port
        from ``uvicorn_server.servers[0].sockets[0].getsockname()`` after
        ``uvicorn_server.started`` turns true.
        """
        return self._uvicorn

    def serve(self, host: str = "127.0.0.1", port: int = 0) -> None:
        """Boot uvicorn programmatically, serving this server (blocking).

        Builds ``uvicorn.Config``/``UvicornServer`` — the subclass owning the
        signal handlers, so the state leaves RUNNING at the signal and not at
        the end of the graceful wait — and runs it. ``port=0``
        lets the OS assign an ephemeral port, discoverable via
        ``uvicorn_server`` once started. ``shutdown_timeout_seconds`` bounds
        uvicorn's wait for open connections, so a response that never ends
        cannot keep the lifespan shutdown — and the applications' own stop —
        from running.
        """
        self._uvicorn = UvicornServer(
            self,
            uvicorn.Config(
                self,
                host=host,
                port=port,
                timeout_graceful_shutdown=self.shutdown_timeout_seconds,
            ),
        )
        self._uvicorn.run()
