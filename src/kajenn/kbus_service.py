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

"""The KajennBus calls of an application, and the requests that arrive on a stream.

``KBusServiceMixin`` is the bus side that every parent of an application has,
in the server and in the process of one application: ``kbus_call`` and
``kbus_post`` for what goes out, ``serve_kbus_message`` and the two stream
methods for what arrives. ``KBusMixin`` adds the dispatcher and the processes
of the external applications, which only the server has.

The class that extends it says which application serves a scope
(``_serving_application``) and which paths are not served here
(``_goes_to_parent``).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import kbus
from genro_tytx import from_tytx, to_tytx

from ._http_metrics import ROUTE_SCOPE_KEY
from .asgi_endpoint import BufferedAsgiEndpoint
from .exceptions import HTTPException, KBusCallError, failure_text
from .http_record import HttpRecord
from .middleware.errors import ErrorMiddleware
from .remote_application import (
    avatar_auth, avatar_from_auth, failure_message, websocket_event, websocket_message,
)
from .session.avatar import Avatar

if TYPE_CHECKING:
    from .request_registry import RequestRegistry
    from .types import ASGIApp, Message, Receive, Scope, Send

__all__ = ["MANAGEMENT_TAGS", "SERVER_MEMBER", "KBusServiceMixin"]

#: The name of the server's own member on its dispatcher.
SERVER_MEMBER = "server"

#: The tags of the management routes: a process that declares one does not get it.
MANAGEMENT_TAGS = frozenset({"SERVER_ADMIN", "AUTH_ADMIN"})


class KBusServiceMixin:
    """The bus side of the parent of an application, composed BEFORE it."""

    requests: RequestRegistry

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._kbus_member: kbus.Member | None = None

    def _serving_application(self, scope: Scope) -> tuple[ASGIApp, Scope]:
        """The application that serves ``scope``, and the scope it receives."""
        raise NotImplementedError(f"{type(self).__name__} does not say who serves a scope")

    def _goes_to_parent(self, path: str) -> bool:
        """Whether the bus call to ``path`` is served by the server process, not here."""
        raise NotImplementedError(f"{type(self).__name__} does not say who serves a path")

    @property
    def kbus_member(self) -> kbus.Member | None:
        """This process's member: ``server`` on the server, ``<code>`` in an application's dedicated process."""
        return self._kbus_member

    async def forward_spa_message(
        self, cid: str, user: str, page_id: str, path: str, payload: str | None,
    ) -> bool:
        """Ask the front to deliver on a page channel opened by this application."""
        if self.kbus_member is None:
            return False
        reply = await self.kbus_member.call(
            f"{SERVER_MEMBER}.spa_push",
            kbus.Message({"cid": cid, "user": user, "page_id": page_id, "path": path},
                         payload.encode() if payload is not None else b""),
        )
        return bool(reply.meta["delivered"])

    async def kbus_call(
        self,
        path: str,
        data: Any = None,
        *,
        auth: Avatar | None = None,
        channel: str | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Call the route at ``path`` with ``data`` and return its decoded answer.

        ``data`` travels as TYTX json, so typed values keep their type. A
        status below 400 returns the TYTX-hydrated body (``None`` when empty);
        any other status raises ``KBusCallError`` carrying the status and the
        body, hydrated when it is JSON and as text otherwise. In a role
        process, a call to the server that fails in transport raises
        ``KBusCallError`` with status 503. ``timeout`` bounds the call in
        seconds: past it the call raises ``TimeoutError``.
        """
        message = self._kbus_message(path, data, auth, channel)
        async with asyncio.timeout(timeout):
            if self._goes_to_parent(path):
                try:
                    reply = await self.kbus_member.call(SERVER_MEMBER, message)
                except kbus.Error as failure:
                    raise KBusCallError(path, error=str(failure), status=503) from failure
            else:
                reply = await self.serve_kbus_message(message)
        status = reply.meta["status"]
        if status >= 400:
            error = from_tytx(reply.payload.decode(errors="replace"), "json")
            raise KBusCallError(path, error=error, status=status)
        return from_tytx(reply.payload.decode(), "json") if reply.payload else None

    async def kbus_post(
        self,
        path: str,
        data: Any = None,
        *,
        auth: Avatar | None = None,
        channel: str | None = None,
    ) -> None:
        """Run the route at ``path`` with ``data``: no answer."""
        message = self._kbus_message(path, data, auth, channel)
        if self._goes_to_parent(path):
            await self.kbus_member.send(SERVER_MEMBER, message)
        else:
            await self.serve_kbus_message(message)

    def _kbus_message(
        self, path: str, data: Any, auth: Avatar | None, channel: str | None
    ) -> kbus.Message:
        """The message of a bus call: TYTX json payload, ``auth`` and ``channel`` when given."""
        meta: dict[str, Any] = {"format": "json", "path": path}
        if auth is not None:
            meta["auth"] = avatar_auth(auth)
        if channel is not None:
            meta["channel"] = channel
        return kbus.Message(meta, to_tytx(data, "json").encode())

    async def serve_kbus_message(self, message: kbus.Message) -> kbus.Message:
        """Serve one message through the demux, as an http request.

        The scope is a ``POST`` of
        ``meta["path"]`` with the TYTX json payload as body and the
        ``x-tytx-transport: json`` header, so the route answers in TYTX json;
        the avatar rebuilt from ``meta["auth"]`` with its group, no session,
        ``"kajenn.kbus": True`` and ``"kajenn.channel"`` when ``meta`` carries
        one. For a message from the process of an application the avatar
        does not get the ``MANAGEMENT_TAGS`` it declares. The answer has
        ``meta={"status", "format": "json"}`` and the
        response body as payload; an ``HTTPException`` becomes its status with
        its detail as TYTX json, any other exception a 500.
        """
        meta = message.meta
        auth = meta.get("auth")
        if auth is not None and meta.get("from", SERVER_MEMBER) != SERVER_MEMBER:
            auth = {**auth, "tags": [tag for tag in auth["tags"] if tag not in MANAGEMENT_TAGS]}
        path = meta["path"]
        scope: Scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json"), (b"x-tytx-transport", b"json")],
            "auth": avatar_from_auth(auth),
            "session": None,
            "kajenn.kbus": True,
        }
        if "channel" in meta:
            scope["kajenn.channel"] = meta["channel"]
        item = self.requests.register(scope)
        try:
            try:
                app, sub_scope = self._serving_application(scope)
                result = await BufferedAsgiEndpoint(app).serve(sub_scope, message.payload)
                status, body = result["status"], result["body"]
            except HTTPException as refused:
                status, body = refused.status, to_tytx(refused.detail, "json").encode()
            except Exception as failure:
                status, body = 500, to_tytx(failure_text(failure), "json").encode()
        finally:
            try:
                await item.run_cleanups()
            finally:
                self.requests.unregister(item)
        return kbus.Message({"status": status, "format": "json"}, body)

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
        if message.meta.get("from") == SERVER_MEMBER and "spa_visit" in message.meta:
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
                sub_scope = scope
                try:
                    app, sub_scope = self._serving_application(scope)
                    result = await BufferedAsgiEndpoint(app).serve(sub_scope, body)
                except Exception as failure:
                    self._log_failure(scope, failure)
                    head = failure_message(failure)
                    head.meta["route_name"] = sub_scope.get(ROUTE_SCOPE_KEY, "")
                    await stream.send(head)
                    await stream.close()
                    async for _ in stream:
                        pass
                    return
                await stream.send(kbus.Message(
                    {"status": result["status"], "headers": result["headers"],
                     "route_name": sub_scope.get(ROUTE_SCOPE_KEY, "")}))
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
        """Run the ``serve_websocket`` of the demuxed application on ``stream``.

        ``receive`` returns the events the mount forwards, and
        ``websocket.disconnect`` with code 1006 once the stream ends or fails;
        ``send`` forwards each event to the mount. When the application
        returns, this direction closes and the stream is drained until the
        mount closes its own.
        """
        scope = HttpRecord().decode_websocket(message.payload)
        if message.meta.get("from") == SERVER_MEMBER and "spa_visit" in message.meta:
            scope["kajenn.spa_visit"] = message.meta["spa_visit"]
            scope["auth"] = avatar_from_auth(message.meta.get("auth"))
        app, target = self._serving_application(scope)

        async def receive() -> Message:
            try:
                return websocket_event(await anext(stream))
            except (StopAsyncIteration, kbus.Error):
                return {"type": "websocket.disconnect", "code": 1006}

        async def send(event: Message) -> None:
            await stream.send(websocket_message(event))

        await app.serve_websocket(target, receive, send)
        try:
            await stream.close()
            async for _ in stream:
                pass
        except kbus.Error:
            return

    async def _stream_answer(self, scope: Scope, body: bytes, stream: kbus.Stream) -> None:
        """Run the demuxed application with ``send`` bound to ``stream``.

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
        served: Scope = scope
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
                    "route_name": served.get(ROUTE_SCOPE_KEY, "")}))
            elif event["type"] == "http.response.body":
                more_body = event.get("more_body", False)
                await stream.send(kbus.Message({"more_body": more_body}, event.get("body", b"")))
                if not more_body:
                    await stream.close()
                    closed = True

        async def routed(scope: Scope, receive: Receive, send: Send) -> None:
            nonlocal closed, served
            try:
                app, served = self._serving_application(scope)
                await app(served, receive, send)
            except Exception as failure:
                if started:
                    raise
                self._log_failure(scope, failure)
                head = failure_message(failure)
                head.meta["route_name"] = served.get(ROUTE_SCOPE_KEY, "")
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
