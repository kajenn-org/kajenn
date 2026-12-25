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

"""Session middleware — session lifecycle driven by the request cookie.

Reads the session token (``Session.token``, not the id) from the request ``Cookie`` header (via the shared
``headers_dict`` scope cache, not a request object), reconnects an existing
session or creates a new ANONYMOUS one through ``server.session_store``
(``store.create()`` with no avatar — capturing an identity into a session is
an explicit act of a login surface), attaches it to ``scope["session"]``,
and wraps ``send`` to add a ``Set-Cookie`` header when the client must
receive a token: a session created here, or a token renewed at login. The header has ``Path=/``, ``HttpOnly``, the configured ``SameSite``,
``Secure`` when the middleware is configured so, and ``Max-Age`` = the session
TTL times ``COOKIE_LIFETIME_FACTOR``. The cookie is deliberately much longer
than the session: the server-side TTL is SLIDING (every request refreshes
``last_access``) while ``Max-Age`` is fixed from issue time, so a same-length
cookie would log an active user out on schedule. With the wide fixed cookie
the server stays the only arbiter of expiry. A handler logs a user in with
``request.session.attach_avatar``; at the end of that request this middleware
gives the session a new token and sends it (``__call__``). The session id does
not change. Handlers stay pure and never set cookies themselves. Armed by ``SessionMixin``; order 400 (the session is on the scope
before the execution point resolves the identity), default OFF. The chain only carries ``http`` scopes, so no
scope filtering happens here.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import TYPE_CHECKING, Any

from ..exceptions import HTTPException
from .base import BaseMiddleware, cookie_value

if TYPE_CHECKING:
    from ..types import ASGIApp, Receive, Scope, Send

__all__ = ["SessionMiddleware", "COOKIE_LIFETIME_FACTOR"]

COOKIE_LIFETIME_FACTOR = 24   # cookie Max-Age = session TTL × this (see module doc)


class SessionMiddleware(BaseMiddleware):
    """Per-server session middleware: cookie in, session on the scope, cookie out."""

    middleware_order = 400
    middleware_default = False

    def __init__(
        self,
        app: ASGIApp,
        server: Any,
        cookie_name: str = "session_id",
        secure: bool = False,
        samesite: str = "lax",
        **options: Any,
    ) -> None:
        """Store the cookie configuration; ``server`` supplies ``session_store``."""
        super().__init__(app, server, **options)
        self._cookie_name = cookie_name
        self._secure = secure
        self._samesite = samesite

    def _cookie_value(self, scope: Scope) -> str | None:
        """The session cookie value carried by the request, or ``None``."""
        return cookie_value(scope, self._cookie_name)

    def without_cookie(self, headers: Any) -> list[tuple[bytes, bytes]]:
        """The request ``headers`` with this layer's cookie taken out of ``Cookie``.

        A ``Cookie`` header that carried nothing else is dropped.
        """
        kept: list[tuple[bytes, bytes]] = []
        for name, value in headers:
            if name.lower() == b"cookie":
                pairs = [pair.strip() for pair in value.decode("latin-1").split(";")]
                pairs = [pair for pair in pairs
                         if pair.partition("=")[0].strip() != self._cookie_name]
                if not any(pairs):
                    continue
                value = "; ".join(pairs).encode("latin-1")
            kept.append((name, value))
        return kept

    def without_set_cookie(self, headers: list[list[str]]) -> list[list[str]]:
        """The answer ``headers``, text pairs, without a ``Set-Cookie`` of this layer's cookie."""
        return [[name, value] for name, value in headers
                if name.lower() != "set-cookie"
                or value.partition("=")[0].strip() != self._cookie_name]

    def get_session(self, scope: Scope) -> Any | None:
        """The session the store holds for this scope's cookie, or ``None``.

        Args:
            scope: any scope carrying cookies — an HTTP request, or the
                handshake of a websocket, which the chain never sees.

        Returns:
            The stored session, or ``None`` when no cookie arrived or the
            store has nothing for it.

        A pure reading: nothing is created here. The anonymous session of a
        first visit is born in ``__call__``, which is where a cookie can be
        issued for it — a websocket handshake has no such moment to offer.
        """
        incoming = self._cookie_value(scope)
        return self.server.session_store.get_by_token(incoming) if incoming else None

    def _set_cookie(self, session: Any) -> tuple[bytes, bytes]:
        """Build the ``Set-Cookie`` header tuple issuing a session to the client.

        ``Max-Age`` is the TTL times ``COOKIE_LIFETIME_FACTOR``: the cookie
        must outlive the sliding server-side expiry (module doc).
        """
        parts = [
            f"{self._cookie_name}={session.token}",
            f"Max-Age={session.meta['ttl'] * COOKIE_LIFETIME_FACTOR}",
            "Path=/",
            "HttpOnly",
            f"SameSite={self._samesite.capitalize()}",
        ]
        if self._secure:
            parts.append("Secure")
        return (b"set-cookie", "; ".join(parts).encode("latin-1"))

    def _write_back(self, session: Any) -> None:
        """Persist the session at request end, but ONLY when it is dirty.

        A read-only request never marks the session dirty (``get`` only refreshes
        ``last_access``), so it stays zero-I/O; a data mutation or a login raised
        the flag, and here it is saved and cleared.
        """
        if session.dirty:
            self.server.session_store.save(session)
            session.clear_dirty()

    @staticmethod
    def _root_key(session: Any) -> tuple[str, str | None] | None:
        """Identity and group of the root avatar, or ``None`` for an anonymous session."""
        root = session.avatar()
        return (root.identity, root.group) if root is not None else None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Attach the session to the scope; issue the cookie when its token is new.

        The store gives the session of the incoming token, or a fresh anonymous
        one when none arrived, it expired or it is unknown. A session created
        here is counted in ``server.event_metrics``.

        When the response starts, the root identity and group are compared with
        those at the start of the request. A difference is a login, a logout of
        the root avatar or a change of group: the store gives the session a new
        token (``renew_token``), so a token known before the login no longer
        leads to the session (kajenn#170). A ``Set-Cookie`` goes out when the
        token is not the one the client sent: a new session or a renewed token.
        The id of the session never changes. The session is written back at
        request end when dirty (``_write_back``), also when the chain raises.

        A handler may answer by raising (``Redirect``, an ``HTTPException``):
        the errors middleware, outside this one, builds that response and sends
        it on its own ``send``. The same check then runs here and the
        ``Set-Cookie`` travels on the exception's ``headers``, which the errors
        middleware forwards; the list is rebound, never changed in place,
        because a caller may have passed a shared one. Any other exception
        gets no cookie: its 500 answer carries no session.
        """
        store = self.server.session_store
        session = self.get_session(scope)
        incoming_token = session.token if session is not None else None
        if session is None:
            session = store.create()
            self.server.event_metrics.record_session_created()
        scope["session"] = session
        start_key = self._root_key(session)
        cookie_checked = False

        def cookie_header() -> tuple[bytes, bytes] | None:
            """Renew the token after a change of root identity; the cookie to send, if any."""
            nonlocal cookie_checked
            cookie_checked = True
            if self._root_key(session) != start_key:
                store.renew_token(session)
            return self._set_cookie(session) if session.token != incoming_token else None

        async def send_with_cookie(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start" and not cookie_checked:
                header = cookie_header()
                if header is not None:
                    message = {**message, "headers": [*message.get("headers", []), header]}
            await send(message)

        try:
            await self.app(scope, receive, send_with_cookie)
        except HTTPException as exc:
            if not cookie_checked:
                header = cookie_header()
                if header is not None:
                    exc.headers = [*exc.headers, header]
            raise
        finally:
            self._write_back(session)
