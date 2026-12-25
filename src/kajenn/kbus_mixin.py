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

"""KajennBus capability: the first mixin over the base server (D17).

The base server is born WITHOUT a KajennBus side. This mixin carries the
applications declared with ``spawner=`` over the kbus library: in the
lifespan of a server that declares one, it builds a ``kbus.Dispatcher`` on
the ``server.kbus`` address and one in-process member named ``server``, and
has each external process started with ONE URL in the environment variable
``KAJENN_KBUS_PARENT``: ``<scheme>://<code>:<token>@<location>``, a fresh
token per spawn. The process connects a ``kbus.Member`` named after its code,
runs its application's ``on_startup``, then calls ``server.joined`` with the
discovery names it answers, the tags and system users its application
declares, and its pid. A mount answers 503 until then. The ``joined`` call
crosses a process boundary: the server checks the shape of what it carries.

The process of an application talks only to the server: the dispatcher refuses
its messages to another process, and a management route refuses it whatever
tag it declares. The one thing it may ask about its own life is
``server.application_failed``, its removal.

Composed BEFORE the server class (``class MyServer(KBusMixin, BaseServer)``)
the mixin peels its own kwargs, forwards the rest, and hooks the lifespan
without the base knowing it.

A route is reachable through the bus as well as through HTTP:
``kbus_call(path, data)`` builds a ``kbus.Message`` and hands it to
``serve_kbus_message``, the one place a message becomes an ASGI scope. In the
server's own process nothing travels, and the data still crosses as JSON
bytes, so nothing the handler does to its arguments reaches the caller.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import secrets
import shutil
import signal
import ssl
import tempfile
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, cast

import kbus
from genro_tytx import from_tytx, to_tytx

from .asgi_endpoint import BufferedAsgiEndpoint
from .auth.mixin import AUTHENTICATION_CODE
from .exceptions import HTTPException, KBusCallError, failure_text
from ._http_metrics import ROUTE_SCOPE_KEY
from .http_record import HttpRecord
from .middleware.errors import ErrorMiddleware
from .remote_application import (
    avatar_auth, avatar_from_auth, failure_message, websocket_event, websocket_message,
)
from .server import MOUNTING, REMOVING
from .session.avatar import Avatar
from .spa_transport import deliver_page_message
from .spawner import PARENT_VARIABLE, SPAWNERS, Spawner

if TYPE_CHECKING:
    from .server import BaseServer
    from .types import Message, Receive, Scope, Send

__all__ = ["KBusMixin"]

logger = logging.getLogger(__name__)

#: The lifespan messages after which the server may end the loop.
LIFESPAN_ENDINGS = frozenset({
    "lifespan.startup.failed", "lifespan.shutdown.complete", "lifespan.shutdown.failed"})

#: The name of the server's own member on its dispatcher.
SERVER_MEMBER = "server"

#: The routes of the ``server`` member an application's process may ask for:
#: ``server`` alone is a route of a mounted application (``kbus_call``).
PROCESS_ROUTES = frozenset({
    SERVER_MEMBER, f"{SERVER_MEMBER}.joined", f"{SERVER_MEMBER}.spa_push",
    f"{SERVER_MEMBER}.application_failed"})

#: The tags of the management routes: a process that declares one does not get it.
MANAGEMENT_TAGS = frozenset({"SERVER_ADMIN", "AUTH_ADMIN"})

#: Seconds a joined process has to confirm it forgot a credential.
FORGET_CREDENTIALS_TIMEOUT = 5.0


class KBusMixin:
    """KajennBus capability mixin, composed BEFORE a server class.

    Constructor kwargs peeled here: ``role`` — ``application:<code>`` in the
    process that hosts one external application; ``kbus_source`` — the
    configuration the spawned processes load; ``kbus`` — the ``server.kbus``
    options (``address``, ``limits``) of the dispatcher started for the
    external applications.
    """

    def __init__(self, **kwargs: Any) -> None:
        self.kbus_role: str | None = kwargs.pop("role", None)
        self.kbus_source: str | None = kwargs.pop("kbus_source", None)
        self.kbus_options: dict[str, Any] = kwargs.pop("kbus", None) or {}
        super().__init__(**kwargs)
        self._role_stop = asyncio.Event()
        self._kbus_member: kbus.Member | None = None
        self._kbus_dispatcher: kbus.Dispatcher | None = None
        self._kbus_address: str | None = None
        self._kbus_socket_dir: str | None = None
        self._kbus_stopping = False
        self._kbus_spawners: dict[str, Spawner] = {}
        self._kbus_pids: dict[str, int] = {}
        self._external_streams: dict[str, set[asyncio.Timeout]] = {}

    @property
    def kbus_member(self) -> kbus.Member | None:
        """This process's member: ``server`` on the server, ``<code>`` in an application's dedicated process."""
        return self._kbus_member

    @property
    def kbus_dispatcher(self) -> kbus.Dispatcher | None:
        """The dispatcher the external processes join; ``None`` outside its lifespan."""
        return self._kbus_dispatcher

    @property
    def kbus_address(self) -> str | None:
        """The address the dispatcher listens on, once it listens."""
        return self._kbus_address

    @property
    def kbus_socket_dir(self) -> str | None:
        """The private directory of the default unix socket, when one was made."""
        return self._kbus_socket_dir

    @property
    def kbus_stopping(self) -> bool:
        """Whether the external processes are being stopped: no relaunch then."""
        return self._kbus_stopping

    @property
    def kbus_spawners(self) -> dict[str, Spawner]:
        """The spawners started so far, by backend name."""
        return self._kbus_spawners

    @property
    def kbus_pids(self) -> dict[str, int]:
        """The pid of every external process that joined, by application code."""
        return self._kbus_pids

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Run the lifespan of a server with external applications inside the
        dispatcher's life; every other scope passes straight through."""
        if scope["type"] == "lifespan" and self.external_applications:
            await self._serve_with_children(scope, receive, send)
            return
        await super().__call__(scope, receive, send)

    @property
    def external_applications(self) -> dict[str, Any]:
        """The mounts whose application runs in a spawned process, by code."""
        return {code: app for code, app in self.applications.items()
                if getattr(app, "spawner", None) is not None}

    @contextlib.asynccontextmanager
    async def open_external(self, code: str, message: kbus.Message) -> AsyncIterator[kbus.Stream]:
        """Open a stream to the process of the external application ``code``.

        Use it as ``async with``. Raises ``kbus.NoSuchMember`` while that
        process has not joined, and the kbus errors of ``Member.open`` otherwise.
        The removal of the application interrupts the block with
        ``kbus.LinkLost``, also while the process has not accepted the stream.
        """
        if code not in self.kbus_pids or self.kbus_member is None:
            raise kbus.NoSuchMember(f"application {code!r} has not joined")
        streams = self._external_streams.setdefault(code, set())
        # No deadline: _cut_off gives it one, which interrupts this block.
        removal = asyncio.timeout(None)
        try:
            async with removal:
                streams.add(removal)
                try:
                    async with self.kbus_member.open(code, message) as stream:
                        yield stream
                finally:
                    streams.discard(removal)
        except TimeoutError:
            if not removal.expired():
                raise
            raise kbus.LinkLost(f"application {code!r} was removed") from None

    async def _check_sender(self, meta: dict[str, Any]) -> None:
        """Refuse what the process of an application may not send: the dispatcher's hook.

        The dispatcher writes ``meta["from"]``. A process speaks only to the
        server, only on ``PROCESS_ROUTES``, and opens no stream: a stream
        carries a request with the identity its sender wrote. A process whose
        application was removed has no secret any more, and speaks no more.
        """
        sender = meta["from"]
        if sender == SERVER_MEMBER:
            return
        if sender not in self.kbus_dispatcher.secrets:
            raise kbus.Refused(f"application {sender!r} was removed")
        if meta["kind"] == "open" or meta["route"] not in PROCESS_ROUTES:
            raise kbus.Refused("the process of an application speaks only to the server")

    async def forget_credentials_everywhere(self, credential: str | None = None) -> None:
        """Forget ``credential`` (every credential when ``None``) here and in every joined process.

        Every joined process is called at once and confirms it forgot;
        returns when all of them answered. A process the bus cannot reach, or
        that does not confirm within ``FORGET_CREDENTIALS_TIMEOUT``, is
        relaunched: the new process starts with an empty cache. The relaunch
        is counted in ``event_metrics``: a process that does not confirm in
        time as a ``forget_credentials`` timeout and an ``unresponsive``
        restart; a process reached whose ``forget_credentials`` raised
        (``kbus.RemoteError``) as an ``unresponsive`` restart; a process the
        bus cannot reach as a ``lost`` restart.
        """
        if credential is None:
            self.forget_all_credentials()
        else:
            self.forget_credential(credential)
        meta = {"credential": credential} if credential is not None else {}

        async def forget_in(code: str, pid: int) -> None:
            try:
                async with asyncio.timeout(FORGET_CREDENTIALS_TIMEOUT):
                    await self.kbus_member.call(f"{code}.forget_credentials", kbus.Message(meta))
            except kbus.RemoteError:
                self._relaunch_unconfirmed(code, pid, "unresponsive")
            except kbus.Error:
                self._relaunch_unconfirmed(code, pid, "lost")
            except TimeoutError:
                self.event_metrics.record_kbus_timeout(code, "forget_credentials")
                self._relaunch_unconfirmed(code, pid, "unresponsive")

        await asyncio.gather(*(forget_in(code, pid) for code, pid in list(self.kbus_pids.items())))

    def _relaunch_unconfirmed(self, code: str, pid: int, cause: str) -> None:
        """Relaunch ``code`` for ``cause`` when ``pid`` is still its joined process."""
        if self.kbus_pids.get(code) == pid:
            del self.kbus_pids[code]
            self._relaunch(code, cause, pid=pid)

    async def _serve_with_children(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        """Start the dispatcher and the external processes around the base lifespan.

        The dispatcher listens on the ``server.kbus`` address — a unix socket
        in a private directory when none is configured — before any
        application hook runs, and the ``server`` member joins it; each
        external process is ensured with a fresh URL without waiting for it to
        join. A member lost while the server runs, or whose process ends without
        being stopped, is relaunched by its spawner. The processes are stopped
        and the dispatcher closed before ``lifespan.shutdown.complete`` (or a
        ``failed`` message) reaches the server, and when a step of the startup
        fails: the server may end the loop as soon as it reads that message.
        """
        if self.kbus_source is None:
            raise RuntimeError("an external application needs a configuration file or template")
        self._kbus_stopping = False
        dispatcher = self._kbus_dispatcher = kbus.Dispatcher(
            {}, limits=self.kbus_options.get("limits"))
        dispatcher.on_message(self._check_sender)
        dispatcher.on_disconnect(self._member_lost)

        async def stopping_send(message: Message) -> None:
            if message["type"] in LIFESPAN_ENDINGS:
                await self._stop_children()
            await send(message)

        try:
            address = self._kbus_listen_address()
            self._kbus_address = await dispatcher.listen(
                address, ssl=self._kbus_server_ssl() if address.startswith("wss://") else None)
            member = kbus.Member(SERVER_MEMBER, secret=secrets.token_hex(32),
                                 handler=self.serve_kbus_call)
            dispatcher.secrets[SERVER_MEMBER] = member.secret
            await member.connect(dispatcher)
            self._kbus_member = member
            for code, app in self.external_applications.items():
                spawner = self.kbus_spawners.get(app.spawner)
                if spawner is None:
                    spawner = self.kbus_spawners[app.spawner] = SPAWNERS[app.spawner](
                        self.kbus_source, shutdown_timeout=self.shutdown_timeout_seconds,
                        on_exit=self._relaunch_role)
                await spawner.ensure(f"application:{code}", url=self._mint_url(code),
                                     environment={})
            await super().__call__(scope, receive, stopping_send)
        finally:
            await self._stop_children()

    def _kbus_server_ssl(self) -> ssl.SSLContext:
        """The TLS context of a ``wss://`` dispatcher: ``certfile`` and ``keyfile``."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.kbus_options["certfile"], self.kbus_options["keyfile"])
        return context

    def _kbus_listen_address(self) -> str:
        """The ``server.kbus`` address, or a unix socket in a fresh 0700 directory."""
        address = self.kbus_options.get("address")
        if address is not None:
            return address
        self._kbus_socket_dir = tempfile.mkdtemp(prefix="kajenn_kbus_")
        os.chmod(self.kbus_socket_dir, 0o700)
        return f"unix://{self.kbus_socket_dir}/kbus.sock"

    async def _stop_children(self) -> None:
        """Stop the processes of the external applications, then close the dispatcher.

        A second call finds nothing left to stop: the spawner forgets a stopped
        role and the dispatcher is dropped once closed.
        """
        self._kbus_stopping = True
        for code, app in self.external_applications.items():
            started = self.kbus_spawners.get(app.spawner)
            if started is not None:
                await started.stop(f"application:{code}")
        self.kbus_pids.clear()
        dispatcher, self._kbus_dispatcher, self._kbus_member = self.kbus_dispatcher, None, None
        if dispatcher is not None:
            await dispatcher.close()
        if self.kbus_socket_dir is not None:
            shutil.rmtree(self.kbus_socket_dir, ignore_errors=True)
            self._kbus_socket_dir = None

    async def unregister_application(self, app: Any) -> None:
        """Cut off and stop the process of an external application, then unregister it."""
        spawner = getattr(app, "spawner", None)
        if spawner is not None:
            self._cut_off(app.code)
            started = self.kbus_spawners.get(spawner)
            if started is not None:
                await started.stop(f"application:{app.code}")
        await super().unregister_application(app)

    def _cut_off(self, code: str) -> None:
        """Serve nothing more to the process of ``code``, and take nothing more from it.

        No new stream opens towards it, every open one is interrupted, and its
        secret is gone: ``_check_sender`` refuses its messages and the
        dispatcher refuses its return.
        """
        self.kbus_pids.pop(code, None)
        if self.kbus_dispatcher is not None:
            self.kbus_dispatcher.secrets.pop(code, None)
        now = asyncio.get_running_loop().time()
        for removal in self._external_streams.pop(code, set()):
            removal.reschedule(now)

    async def remove_in_process(self, code: str) -> None:
        """Run the removal of the application ``code`` in its process, bounded in time.

        The process runs ``on_remove`` on the real application and does not
        run ``on_shutdown`` when it ends. Past ``shutdown_timeout_seconds``, or
        when the process is not reachable, the removal goes on without it: the
        log says that ``on_remove`` did not complete.
        """
        if self.kbus_member is None:
            return
        try:
            async with asyncio.timeout(self.shutdown_timeout_seconds):
                await self.kbus_member.call(f"{code}.remove", kbus.Message())
        except TimeoutError:
            self.event_metrics.record_kbus_timeout(code, "remove")
            logger.error("application %r: on_remove did not complete in %s seconds", code,
                         self.shutdown_timeout_seconds)
        except kbus.Error as failure:
            logger.error("application %r: on_remove did not complete: %s", code, failure)

    async def start_external(self, app: Any) -> None:
        """Start the process of an external application added to a running server.

        ``RuntimeError`` when the server started no dispatcher: only a server
        that declared an external application at boot listens for joins.
        """
        if self.kbus_dispatcher is None:
            raise RuntimeError("this server started no KajennBus dispatcher: an external "
                               "application must be declared at boot")
        spawner = self.kbus_spawners.get(app.spawner)
        if spawner is None:
            spawner = self.kbus_spawners[app.spawner] = SPAWNERS[app.spawner](
                self.kbus_source, shutdown_timeout=self.shutdown_timeout_seconds,
                on_exit=self._relaunch_role)
        await spawner.ensure(f"application:{app.code}", url=self._mint_url(app.code),
                             environment={})

    def _mint_url(self, code: str) -> str:
        """A fresh URL for the process of ``code``; the previous token stops admitting."""
        token = secrets.token_hex(32)
        self.kbus_dispatcher.secrets[code] = token
        scheme, _, location = self.kbus_address.partition("://")
        return f"{scheme}://{code}:{token}@{location}"

    async def _member_lost(self, name: str, reason: Exception | None) -> None:
        """Hand a joined external member that disconnected back to its spawner."""
        pid = self.kbus_pids.pop(name, None)
        if pid is not None and not self.kbus_stopping:
            self._relaunch(name, "lost", pid=pid)

    def _relaunch_role(self, role: str) -> None:
        """Hand a role whose process ended unrequested back to its spawner.

        A process with no pid recorded never joined: it is also counted as a
        start failure in ``event_metrics``.
        """
        code = role.partition(":")[2]
        if self.kbus_pids.pop(code, None) is None:
            self.event_metrics.record_start_failure(code)
        self._relaunch(code, "exited")

    def _relaunch(self, code: str, cause: str, pid: int | None = None) -> None:
        """Ask the spawner of ``code`` to ensure it again with a new URL, counting ``cause``.

        An application being removed, or already gone, is not started again.
        """
        if code not in self.applications or self.application_state(code)[1] == REMOVING:
            return
        self.event_metrics.record_restart(code, cause)
        app = self.external_applications[code]
        self.kbus_spawners[app.spawner].relaunch(
            f"application:{code}", mint=lambda: self._mint_url(code),
            environment={}, pid=pid)

    def _external_joined(self, code: str, meta: dict[str, Any]) -> None:
        """Index the well-known paths of a process that joined, record its pid, wake its mount.

        ``meta["well_known"]`` and ``meta["default_well_known"]`` — the paths
        its application answers and the ones it gives as default, public path →
        route — replace the paths a previous process presented. A value that is
        not a dict of non-empty strings, and a path another application holds
        in the same dict, are refused with ``kbus.Refused``.

        ``meta["declared_tags"]`` and ``meta["system_users"]`` — the
        declarations of its application — are kept on the mount; a value that
        is not a list of dicts is refused with ``kbus.Refused``. When the
        authentication application is mounted, it creates their missing records.

        ``meta["started"]`` false says that ``on_startup`` raised: the
        application stays disabled, as one of this process does. One that a
        previous process had enabled is disabled again, until a process of it
        starts.
        """
        presented = {name: meta.get(name) for name in ("well_known", "default_well_known")}
        for name, routes in presented.items():
            if not (isinstance(routes, dict)
                    and all(isinstance(item, str) and item
                            for pair in routes.items() for item in pair)):
                raise kbus.Refused(
                    f"application {code!r} refused: {name} is not a dict of non-empty strings")
        declarations = {name: meta.get(name) for name in ("declared_tags", "system_users")}
        for name, records in declarations.items():
            if not (
                isinstance(records, list) and all(isinstance(record, dict) for record in records)
            ):
                raise kbus.Refused(f"application {code!r} refused: {name} is not a list of dicts")
        app = self.external_applications[code]
        try:
            self.claim_well_known(app, presented["well_known"], presented["default_well_known"])
        except ValueError as exc:
            raise kbus.Refused(f"application {code!r} refused: {exc}") from exc
        self.kbus_spawners[app.spawner].joined(f"application:{code}")
        self.kbus_pids[code] = meta["pid"]
        app.mark_joined(declarations["declared_tags"], declarations["system_users"],
                        started=meta["started"])
        if not meta["started"]:
            logger.error("application %r: on_startup raised in its process: the application "
                         "stays disabled", code)
            if self.is_enabled(code):
                self.disable_application(code, MOUNTING)
                self.lifespan.start_activation(app)
        authentication = self.applications.get(AUTHENTICATION_CODE)
        if authentication is not None:
            authentication.create_declared_records(app)

    async def serve_kbus_call(self, message: kbus.Message, reply: Any) -> None:
        """The handler of the member: an http or websocket stream, ``joined``
        or ``application_failed`` from a process, ``forget_credentials``,
        ``remote_call`` or ``remove`` from the server, or a message to serve.

        ``application_failed`` removes the application of the process that
        sent it. The answer says that the removal started: the removal is a
        task of its own, which goes on when the answer is lost.

        ``reply`` is a ``kbus.Stream`` for a forwarded http request or
        websocket, ``None`` for a send: the message is served, nothing answers.
        """
        if isinstance(reply, kbus.Stream):
            if message.meta.get("format") == "websocket":
                await self._serve_websocket_stream(message, reply)
            else:
                await self._serve_http_stream(message, reply)
            return
        if message.meta["route"] == "joined":
            self._external_joined(message.meta["from"], message.meta)
            await reply.send(kbus.Message())
            return
        if message.meta["route"] == "application_failed":
            self.begin_removal(message.meta["from"], failed=True)
            if reply is not None:
                await reply.send(kbus.Message())
            return
        if message.meta["route"] == "remove":
            await self.remove_live(self.kbus_role.partition(":")[2])
            await reply.send(kbus.Message())
            return
        if message.meta["route"] == "spa_push":
            source = message.meta["from"]
            if self.kbus_role is not None or source not in self.external_applications:
                raise kbus.Refused("SPA push requires a mounted application's process")
            meta = message.meta
            delivered = await deliver_page_message(
                cast("BaseServer", self), source, meta["cid"], meta["user"], meta["page_id"], meta["path"],
                message.payload.decode() if message.payload else None)
            await reply.send(kbus.Message({"delivered": delivered}))
            return
        if message.meta["route"] == "remote_call":
            await reply.send(await self._serve_remote_call(message))
            return
        if message.meta["route"] == "forget_credentials":
            if "credential" in message.meta:
                self.forget_credential(message.meta["credential"])
            else:
                self.forget_all_credentials()
            if reply is not None:
                await reply.send(kbus.Message())
            return
        answer = await self.serve_kbus_message(message)
        if reply is not None:
            await reply.send(answer)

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

    async def _serve_remote_call(self, message: kbus.Message) -> kbus.Message:
        """Run ``meta["method"]`` on the hosted application and answer with its result.

        Accepted only in an application's dedicated process and only from the
        server member (``meta["from"]``): the server process, and a spawned
        process for a call from another member, raise ``kbus.Refused``, so a
        spawned process cannot make the server or another spawned process run
        a method. ``args`` and ``kwargs`` arrive as TYTX json; a sync
        method is called, an async one awaited; the result answers as TYTX
        json. An exception of the method reaches the caller as a kbus error
        reply.
        """
        if self.kbus_role is None:
            raise kbus.Refused("remote_call is accepted only in an application's process")
        if message.meta["from"] != SERVER_MEMBER:
            raise kbus.Refused("remote_call is accepted only from the server")
        app = self.applications[self.kbus_role.partition(":")[2]]
        method = getattr(app, message.meta["method"])
        call = from_tytx(message.payload.decode(), "json")
        if inspect.iscoroutinefunction(method):
            result = await method(*call["args"], **call["kwargs"])
        else:
            result = method(*call["args"], **call["kwargs"])
        return kbus.Message({}, to_tytx(result, "json").encode())

    async def run_role(self) -> None:
        """Live as the process of one role: lifespan, join, wait, shutdown.

        No HTTP listener is opened. The URL is popped from
        ``KAJENN_KBUS_PARENT``; the member connects before the hosted
        application's ``on_startup`` runs, so that it can call the server or
        give up. After it, the process calls ``server.joined``
        with the well-known paths that application answers and gives as default
        (``active_well_known()`` and ``active_default_well_known()``, public path
        → route), its ``declared_tags`` and ``system_users``, the pid, and
        ``started``, false when ``on_startup`` raised.
        SIGTERM, SIGINT or the loss of the connection to the server closes the
        member and runs the shutdown. A removal in progress ends first; the
        removed application is no longer registered, so the shutdown does not
        run its ``on_shutdown``.
        """
        scheme, _, rest = os.environ.pop(PARENT_VARIABLE).partition("://")
        credentials, _, location = rest.partition("@")
        code, _, token = credentials.partition(":")
        stop = self._role_stop
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        inbox: asyncio.Queue[Message] = asyncio.Queue()
        outbox: asyncio.Queue[Message] = asyncio.Queue()
        app = self.applications[code]
        member = kbus.Member(code, secret=token, handler=self.serve_kbus_call,
                             limits=self.kbus_options.get("limits"))
        await member.connect(f"{scheme}://{location}", ssl=ssl.create_default_context(
            cafile=self.kbus_options.get("cafile")) if scheme == "wss" else None)
        self._kbus_member = member
        lifespan = asyncio.create_task(
            self({"type": "lifespan", "asgi": {"version": "3.0"}}, inbox.get, outbox.put))
        await inbox.put({"type": "lifespan.startup"})
        started = await outbox.get()
        if started["type"] != "lifespan.startup.complete":
            await member.close()
            raise RuntimeError(f"role {self.kbus_role} failed to start: {started}")
        try:
            if self.application_state(code)[1] != REMOVING and code in self.applications:
                await member.call(f"{SERVER_MEMBER}.joined", kbus.Message({
                    "well_known": app.active_well_known(),
                    "default_well_known": app.active_default_well_known(),
                    "declared_tags": app.declared_tags,
                    "system_users": app.system_users,
                    "pid": os.getpid(),
                    "started": code not in self.lifespan.failed_startups}))
            ended = asyncio.create_task(member.connected.wait_closed())
            stopped = asyncio.create_task(stop.wait())
            await asyncio.wait({ended, stopped}, return_when=asyncio.FIRST_COMPLETED)
            ended.cancel()
            stopped.cancel()
        finally:
            if self.application_state(code)[1] == REMOVING:
                await self.remove_live(code)
            await member.close()
            await inbox.put({"type": "lifespan.shutdown"})
            await outbox.get()
            await lifespan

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

    def _goes_to_parent(self, path: str) -> bool:
        """In an application's dedicated process, a path outside it goes to the server."""
        if self.kbus_role is None:
            return False
        segment = path.lstrip("/").partition("/")[0]
        return self.application_at(segment) is None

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
                app, sub_scope = self.demux(scope)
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
                    app, sub_scope = self.demux(scope)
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
        app, target = self.demux(scope)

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
                app, served = self.demux(scope)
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

