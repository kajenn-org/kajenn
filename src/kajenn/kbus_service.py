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

"""The KajennBus calls of an application.

``KBusServiceMixin`` is the bus side that every parent of an application has,
in the server and in the process of a remote application: ``kbus_call`` and
``kbus_post`` for what goes out, ``serve_kbus_message`` for a message served
here. ``KBusMixin`` adds the dispatcher and the processes of the external
applications, which only the server has. ``RemoteParent`` adds the requests
that the server sends to its application.

The class that extends it says which application serves a scope
(``_serving_application``) and which paths are not served here
(``_goes_to_parent``).
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import kbus
from genro_tytx import from_tytx, to_tytx

from .asgi_endpoint import BufferedAsgiEndpoint
from .exceptions import HTTPException, KBusCallError, failure_text
from .remote_application import (
    avatar_auth, avatar_from_auth,
)
from .session.avatar import Avatar

if TYPE_CHECKING:
    from .request_registry import RequestRegistry
    from .types import ASGIApp, Scope

__all__ = ["MANAGEMENT_TAGS", "PROTOCOL", "SERVER_MEMBER", "KBusServiceMixin"]

#: The number of the exchange between the server and the process of a remote
#: application: what each side sends and expects. A change that the other side
#: does not understand takes the next number; the server refuses any other one.
PROTOCOL = 2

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

    def _serving_application(
        self, scope: Scope, own_path: str | None = None
    ) -> tuple[ASGIApp, Scope]:
        """The application that serves ``scope``, and the scope it receives.

        ``own_path`` is the path that application receives, when the server
        already chose it.
        """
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
        ``KBusCallError`` with status 503. When the server answers that the
        route is of the calling application itself, the call is served here,
        at the path the server gives: it does not cross the bus again and does
        not wait for a place among the requests that the server forwards.
        ``timeout`` bounds the call in
        seconds: past it the call raises ``TimeoutError``.
        """
        message = self._kbus_message(path, data, auth, channel)
        async with asyncio.timeout(timeout):
            if self._goes_to_parent(path):
                try:
                    reply = await self.kbus_member.call(SERVER_MEMBER, message)
                except kbus.Error as failure:
                    raise KBusCallError(path, error=str(failure), status=503) from failure
                if "own_path" in reply.meta:
                    reply = await self.serve_kbus_message(message, reply.meta["own_path"])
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

    async def serve_kbus_message(
        self, message: kbus.Message, own_path: str | None = None
    ) -> kbus.Message:
        """Serve one message through the demux, as an http request.

        With ``own_path`` the server already did the demux: the application of
        this process serves the message at that path.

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
                app, sub_scope = self._serving_application(scope, own_path)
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
