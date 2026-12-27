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

"""What a remote application finds in ``self.server``.

``RemoteParent`` holds one application, in a process of its own. It gives the
services of ``ApplicationParent`` and those of the capabilities an application
uses (authentication, plugins, tasks, storage) over the configuration that the
server sent. What needs the other applications or the browser goes to the
server over the KajennBus: ``kbus_call`` and ``kbus_post`` outside its own
mount, ``applications_broadcast``, ``send_message``, ``application_failed``.

It is not a server: it opens no listener, reads no configuration file and holds
no session. The server resolves the mount, the session and the refusals, then
sends the request with the scope that the application receives in process.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NoReturn

import kbus
from genro_tytx import from_tytx, to_tytx

from .._http_metrics import ROUTE_SCOPE_KEY
from ..application import broadcast_hook_names
from ..application_parent import ApplicationParent
from ..asgi_endpoint import BufferedAsgiEndpoint
from ..auth.mixin import DEFAULT_CREDENTIAL_CACHE_TTL, AuthMixin
from ..exceptions import ExternalFailure, HTTPException, HTTPUnauthorized
from ..http_record import HttpRecord
from ..kbus_service import SERVER_MEMBER, KBusServiceMixin
from ..lifespan import RUNNING
from ..middleware.errors import ErrorMiddleware
from ..plugin_mixin import PluginMixin
from ..remote_application import (
    PROXY_OPTIONS, avatar_from_auth, failure_message, websocket_event, websocket_message,
)
from ..response import Response
from ..site_home import SiteHome
from ..storage_mixin import build_storage
from ..tasks import TaskMixin
from ..websocket import WebSocketRegistry
from ..wsx_payload import SerializedWsxPayload

if TYPE_CHECKING:
    from genro_storage import StorageManager

    from ..application import BaseApplication
    from ..config.transport import ReceivedConfiguration
    from ..db import DbHandlerBase
    from ..session.avatar import Avatar
    from ..types import ASGIApp, Message, Receive, Scope, Send

__all__ = ["RemoteParent"]

logger = logging.getLogger(__name__)


class RemoteParent(KBusServiceMixin, AuthMixin, PluginMixin, TaskMixin, ApplicationParent):
    """The parent of one remote application, in the process of that application.

    ``config`` is the configuration the server sent, ``code`` the application to
    build from it, ``member`` the connection to the server.
    """

    def __init__(self, config: ReceivedConfiguration, code: str, member: kbus.Member) -> None:
        settings = config.server_kwargs()
        super().__init__(plugins=config.plugins_config(), tasks=settings.get("tasks", True),
                         max_threads=settings.get("max_threads"))
        self.config = config
        self.debug: bool | str = settings.get("debug", False)
        self.abort_on_fatal_boot_error = True
        """A database that does not open ends this process: the server starts it again."""
        self.external_url: str | None = (settings.get("external_url") or "").rstrip("/") or None
        site = config.site_kwargs()
        self.site_name: str | None = site.get("site_name")
        self.site_home = SiteHome(site["site_home"]) if "site_home" in site else None
        self.kbus_role = f"application:{code}"
        self._kbus_member = member
        self._storage: StorageManager | None = None
        self._websockets = WebSocketRegistry()
        self._ready = False
        self._removal: asyncio.Task[None] | None = None
        app_class, app_kwargs = config.application_entry(config.node(f"applications.{code}"))
        self.application: BaseApplication = app_class(
            **{name: value for name, value in app_kwargs.items() if name not in PROXY_OPTIONS})
        self.application.server = self
        self._applications[code] = self.application
        for database in config.databases():
            self.add_database(database["name"], database["params"], database["handler_class"])

    @property
    def applications(self) -> NoReturn:
        """An error: the other applications are not in this process."""
        raise RuntimeError(
            "server.applications is not available in the process of a remote application: "
            "send a command to a route of the other application with server.kbus_call")

    @property
    def login_settings(self) -> dict[str, str] | None:
        """The public login links at startup, without access to the server's registry."""
        return self.config.login_settings

    @property
    def websockets(self) -> WebSocketRegistry:
        """Raw sockets registered by the hosted application in this process only."""
        return self._websockets

    def refusal(self, app: BaseApplication) -> Response | None:
        """Local lifecycle check after the primary has admitted the request.

        Public access and administrative enablement belong to the primary.
        This check can refuse an admitted handshake, never authorize one.
        """
        if (app is not self.application or not self._ready or self.state != RUNNING
                or self._removal is not None or not self.is_enabled(app.code)
                or app.code in self.lifespan.failed_startups):
            return Response(content="Service Unavailable", status_code=503, media_type="text/plain")
        return None

    def is_enabled(self, code: str) -> bool:
        """Whether ``code`` is the application of this process, not removed."""
        return code in self.hosted_applications

    @property
    def db_handler_class(self) -> type[DbHandlerBase] | None:
        """The ``databases(handler_class=...)`` default of the configuration."""
        return self.config("databases.handler_class", default=None)

    @property
    def storage(self) -> StorageManager:
        """The storage the configuration declares, built at the first read."""
        if self._storage is None:
            self._storage = build_storage(*(self.config.storage_config() or (None, None)))
        return self._storage

    @property
    def _authenticates(self) -> bool:
        """The authentication application is in the server: every question goes there."""
        return True

    @property
    def credential_cache_ttl(self) -> float:
        """The ``cache_ttl`` that the server declares for ``_auth``."""
        ttl: float | None = self.config.credential_cache_ttl
        return DEFAULT_CREDENTIAL_CACHE_TTL if ttl is None else ttl

    # ── what goes to the server ────────────────────────────────────────

    def use_member(self, member: kbus.Member) -> None:
        """Reach the server with ``member``: the previous connection is lost."""
        self._kbus_member = member

    async def join(self, started: bool) -> None:
        """Tell the server that the startup ended, with what the application declares.

        ``started`` is false when the application did not start. An application
        removed during its startup does not join.
        """
        self._ready = True
        if self._removal is not None:
            return
        app = self.application
        await self._ask_server("joined", {
            "well_known": app.active_well_known(),
            "default_well_known": app.active_default_well_known(),
            "declared_tags": app.declared_tags,
            "system_users": app.system_users,
            "broadcast_hooks": broadcast_hook_names(type(app)),
            "serves_websocket": hasattr(app, "serve_websocket"),
            "uses_session_websocket": getattr(app, "uses_session_websocket", False),
            "uses_spa_visits": getattr(app, "uses_spa_visits", False),
            "pid": os.getpid(),
            "started": started})

    async def _ask_server(self, route: str, meta: dict[str, Any] | None = None,
                          payload: bytes = b"") -> kbus.Message:
        """Call ``route`` of the server's own member."""
        return await self.kbus_member.call(f"{SERVER_MEMBER}.{route}", kbus.Message(meta or {}, payload))

    async def socket_identity(self, app: BaseApplication, scope: Scope) -> Avatar | None:
        """Ask the primary on each call. No credential or session lives here."""
        ref = scope.get("kajenn.socket_ref")
        if (scope.get("type") != "websocket" or not isinstance(ref, str)
                or self.refusal(app) is not None):
            raise HTTPUnauthorized("inactive socket")
        try:
            reply = await self._ask_server("socket_identity", {"socket_ref": ref})
        except kbus.Error:
            raise HTTPUnauthorized("socket authentication failed") from None
        return avatar_from_auth(reply.meta["auth"])

    def _goes_to_parent(self, path: str) -> bool:
        """Every path but those under the mount of this application.

        The application on the site root (``mount=""``) does not know which
        first segments the server gives to another one: the server decides.
        """
        return not self._mount or path.lstrip("/").partition("/")[0] != self._mount

    @property
    def _mount(self) -> str:
        """The first segment of the paths of this application, ``""`` on the site root."""
        mount = self.application.mount
        return self.application.code if mount is None else mount

    def _serving_application(
        self, scope: Scope, own_path: str | None = None
    ) -> tuple[ASGIApp, Scope]:
        """The application of this process, at ``own_path`` or at ``path`` without its mount."""
        if own_path is None:
            own_path = "/" + scope["path"].lstrip("/").partition("/")[2]
        return self.application, {**scope, "path": own_path}

    async def application_failed(self, app: BaseApplication) -> None:  # noqa: ARG002
        """Ask the server to remove this application, which gives up.

        Returns when the server started the removal, which then runs
        ``on_remove`` here.
        """
        await self._ask_server("application_failed")

    async def send_message(self, page_id: str, path: str, data: Any = None) -> bool:
        """Write one message onto the socket of ``page_id``, which the server holds.

        The arguments and the answer are those of ``BaseServer.send_message``.
        """
        text = None if data is None else to_tytx(data, "json")
        return await self.send_serialized_message(page_id, path, SerializedWsxPayload(text))

    async def send_serialized_message(
        self, page_id: str, path: str, payload: SerializedWsxPayload
    ) -> bool:
        """``send_message`` for a value already serialized."""
        meta = {"page_id": page_id, "path": path, "data": payload.text is not None}
        reply = await self._ask_server("send_message", meta, (payload.text or "").encode())
        return bool(reply.meta["delivered"])

    async def applications_broadcast(
        self,
        method_name: str,
        *args: Any,
        on_error: Callable[[str, Exception], Any] | None = None,
        reverse: bool = False,
        **kwargs: Any,
    ) -> list[tuple[str, Any]]:
        """Ask the server to call ``method_name`` on every application, this one included.

        The arguments and the answers travel as TYTX json. Without
        ``on_error`` the first application that raises ends the broadcast with
        a ``kbus.RemoteError``. With it, the server asks every application, then
        each failure reaches ``on_error`` here as an ``ExternalFailure``. The
        hooks that the server itself calls (``on_shutdown`` and the others of
        ``BaseApplication``) are refused.
        """
        call = {"args": list(args), "kwargs": kwargs, "reverse": reverse}
        reply = await self._ask_server(
            "applications_broadcast", {"method": method_name, "collect": on_error is not None},
            to_tytx(call, "json").encode())
        answer = from_tytx(reply.payload.decode(), "json")
        for code, failure in answer["failures"]:
            on_error(code, ExternalFailure(failure))
        return [(code, result) for code, result in answer["answers"]]

    # ── what the server sends ──────────────────────────────────────────

    async def serve(self, message: kbus.Message, reply: Any) -> None:
        """Serve one message of the server: a request, or a call about the application.

        The routes are ``remove``, ``remote_call`` and ``forget_credentials``;
        any other one is refused. Before the end of the startup only ``remove``
        is served: an application may give up inside its ``on_startup``.
        """
        route = message.meta["route"]
        if route != "remove" and not self._ready:
            raise kbus.Refused(f"application {self.application.code!r} has not started")
        if isinstance(reply, kbus.Stream):
            if message.meta["format"] == "websocket":
                await self._serve_websocket_stream(message, reply)
            else:
                await self._serve_http_stream(message, reply)
        elif route == "remove":
            await self._remove()
            await reply.send(kbus.Message())
        elif route == "remote_call":
            await reply.send(await self._serve_remote_call(message))
        elif route == "forget_credentials":
            if "credential" in message.meta:
                self.forget_credential(message.meta["credential"])
            else:
                self.forget_all_credentials()
            await reply.send(kbus.Message())
        else:
            raise kbus.Refused(f"the process of an application does not serve {route!r}")

    async def _serve_remote_call(self, message: kbus.Message) -> kbus.Message:
        """Run ``meta["method"]`` on the application and answer with its result.

        ``args`` and ``kwargs`` arrive as TYTX json; a sync method is called, an
        async one awaited; the result answers as TYTX json. An exception of the
        method reaches the server as a kbus error reply.
        """
        method = getattr(self.application, message.meta["method"])
        call = from_tytx(message.payload.decode(), "json")
        if inspect.iscoroutinefunction(method):
            result = await method(*call["args"], **call["kwargs"])
        else:
            result = method(*call["args"], **call["kwargs"])
        return kbus.Message({}, to_tytx(result, "json").encode())

    async def _remove(self) -> None:
        """Run the removal of the application once, and return when it ended.

        It is a task of its own: a call that is cancelled leaves it in progress.
        """
        if self._removal is None:
            self._removal = asyncio.create_task(self._run_on_remove())
        await self.removed()

    async def removed(self) -> None:
        """Wait for the end of the removal in progress, if there is one."""
        if self._removal is not None:
            await asyncio.wait({self._removal})

    async def _run_on_remove(self) -> None:
        """Run ``on_remove``; the application then receives no ``on_shutdown``."""
        handler = self.application.on_remove
        try:
            if inspect.iscoroutinefunction(handler):
                await handler()
            else:
                handler()
        except Exception:
            logger.exception("%s.on_remove raised", type(self.application).__name__)
        self._applications.clear()

    async def _serve_http_stream(self, message: kbus.Message, stream: kbus.Stream) -> None:
        """Serve a stream opened with an ``HttpRecord`` and answer on it.

        ``meta["auth"]`` becomes the avatar, ``meta["channel"]`` the scope's
        ``"kajenn.channel"``, ``meta["kbus"]`` its ``"kajenn.kbus"`` and each key
        of ``meta["genro"]`` its ``"genro.<key>"``. The answer is one message ``{"status",
        "headers", "route_name"}``, one message ``{"more_body"}`` per body chunk with the
        chunk as payload, then the close of this
        direction; a ``WSK`` answer is buffered and adapted first, a raised
        exception answered as the server's ``ErrorMiddleware`` answers it.
        ``route_name`` is what the application wrote under ``"kajenn.route"`` in
        its scope (``""`` when nothing); a failure message carries it too, the
        first message of the answer in either case.
        """
        scope, body = HttpRecord().decode_request(message.payload)
        auth = message.meta.get("auth")
        scope["auth"] = avatar_from_auth(auth)
        scope["session"] = None
        if "spa_visit" in message.meta:
            scope["kajenn.spa_visit"] = message.meta["spa_visit"]
        if message.meta.get("kbus"):
            scope["kajenn.kbus"] = True
        if "channel" in message.meta:
            scope["kajenn.channel"] = message.meta["channel"]
        for key, value in message.meta.get("genro", {}).items():
            scope[f"genro.{key}"] = value
        item = self.requests.register(scope)
        try:
            if scope["method"] == "WSK":
                try:
                    result = await BufferedAsgiEndpoint(self.application).serve(scope, body)
                except Exception as failure:
                    self._log_failure(scope, failure)
                    head = failure_message(failure)
                    head.meta["route_name"] = scope.get(ROUTE_SCOPE_KEY, "")
                    await stream.send(head)
                    await stream.close()
                    async for _ in stream:
                        pass
                    return
                await stream.send(kbus.Message(
                    {"status": result["status"], "headers": result["headers"],
                     "route_name": scope.get(ROUTE_SCOPE_KEY, "")}))
                await stream.send(kbus.Message({"more_body": False}, result["body"]))
                await stream.close()
                async for _ in stream:
                    pass
                return
            await self._stream_answer(scope, body, stream)
        finally:
            try:
                await item.run_cleanups()
            finally:
                self.requests.unregister(item)

    def _log_failure(self, scope: Scope, failure: Exception) -> None:
        """Log ``failure`` as the server's ``ErrorMiddleware`` logs an unhandled error.

        An ``HTTPException`` is an answer, not an error: it is not logged.
        """
        if not isinstance(failure, HTTPException):
            ErrorMiddleware(None, self).logger.exception(
                "unhandled error serving %s", scope["path"])

    async def _serve_websocket_stream(
        self, message: kbus.Message, stream: kbus.Stream
    ) -> None:
        """Run the ``serve_websocket`` of the application on ``stream``.

        ``receive`` returns the events the mount forwards, and
        ``websocket.disconnect`` with code 1006 once the stream ends or fails;
        ``send`` forwards each event to the mount. When the application
        returns, this direction closes and the stream is drained until the
        mount closes its own.
        """
        scope = HttpRecord().decode_websocket(message.payload)
        if "socket_ref" in message.meta:
            scope["kajenn.socket_ref"] = message.meta["socket_ref"]
        if "spa_visit" in message.meta:
            scope["kajenn.spa_visit"] = message.meta["spa_visit"]
            scope["auth"] = avatar_from_auth(message.meta.get("auth"))

        async def receive() -> Message:
            try:
                return websocket_event(await anext(stream))
            except (StopAsyncIteration, kbus.Error):
                return {"type": "websocket.disconnect", "code": 1006}

        async def send(event: Message) -> None:
            await stream.send(websocket_message(event))

        await self.application.serve_websocket(scope, receive, send)
        try:
            await stream.close()
            async for _ in stream:
                pass
        except kbus.Error:
            return

    async def _stream_answer(self, scope: Scope, body: bytes, stream: kbus.Stream) -> None:
        """Run the application with ``send`` bound to ``stream``.

        The other direction of the stream carries no data: its abort, or the
        loss of the link, makes ``receive`` return ``http.disconnect`` and
        cancels the application. An exception raised before the answer started
        travels as one ``failure_message`` and closes this direction; an answer
        that fails after its start, or that returns unfinished, aborts the
        stream. The first message carries under ``route_name`` what the application
        wrote under ``"kajenn.route"`` in its scope, ``""`` when nothing.
        """
        requested = False
        started = False
        closed = False
        left = asyncio.Event()

        async def receive() -> Message:
            nonlocal requested
            if not requested:
                requested = True
                return {"type": "http.request", "body": body, "more_body": False}
            await left.wait()
            return {"type": "http.disconnect"}

        async def send(event: Message) -> None:
            nonlocal closed, started
            if event["type"] == "http.response.start":
                started = True
                await stream.send(kbus.Message({
                    "status": event["status"],
                    "headers": [[name.decode("latin-1"), value.decode("latin-1")]
                                for name, value in event.get("headers", [])],
                    "route_name": scope.get(ROUTE_SCOPE_KEY, "")}))
            elif event["type"] == "http.response.body":
                more_body = event.get("more_body", False)
                await stream.send(kbus.Message({"more_body": more_body}, event.get("body", b"")))
                if not more_body:
                    await stream.close()
                    closed = True

        async def routed(scope: Scope, receive: Receive, send: Send) -> None:
            nonlocal closed
            try:
                await self.application(scope, receive, send)
            except Exception as failure:
                if started:
                    raise
                self._log_failure(scope, failure)
                head = failure_message(failure)
                head.meta["route_name"] = scope.get(ROUTE_SCOPE_KEY, "")
                await stream.send(head)
                await stream.close()
                closed = True

        answering = asyncio.create_task(ErrorMiddleware(routed, self)(scope, receive, send))

        async def watch() -> None:
            try:
                async for _ in stream:
                    pass
            except kbus.Error:
                left.set()
                answering.cancel()

        watching = asyncio.create_task(watch())
        await asyncio.wait({answering})
        if answering.cancelled():
            await watching
            return
        if answering.exception() is not None or not closed:
            watching.cancel()
            await stream.abort("the answer failed")
            return
        await watching
