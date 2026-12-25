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
has each external process (``kajenn.remote``) started with ONE URL in the
environment variable ``KAJENN_KBUS_PARENT``:
``<scheme>://<code>:<token>@<location>``, a fresh token per spawn. The process
connects a ``kbus.Member`` named after its code, asks ``server.configuration``
for the part of the configuration its application may read, runs its
``on_startup``, then calls ``server.joined`` with the
discovery names it answers, the tags and system users its application
declares, and its pid. A mount answers 503 until then. The ``joined`` call
crosses a process boundary: the server checks the shape of what it carries.

The environment of the process is not that of the server. It holds the
variables of ``KAJENN_VARIABLES``, the ones an
``EnvResolver`` of the configuration it receives reads, and the ones the recipe
declares with ``environment_names``. The spawner adds those of the machine
the process runs on.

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
import dataclasses
import json
import logging
import os
import secrets
import shutil
import ssl
import sys
import tempfile
from collections.abc import AsyncIterator
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import kbus
from genro_tytx import from_tytx, to_tytx

from .application import BaseApplication, is_broadcast_hook
from .auth.mixin import AUTHENTICATION_CODE
from .config.handler import ConfigError
from .config.transport import dump_configuration, variable_names
from .exceptions import failure_text
from .kbus_service import PROTOCOL, SERVER_MEMBER, KBusServiceMixin
from .server import MOUNTING, REMOVING
from .spa_transport import deliver_page_message
from .spawner import OPTIONS_VARIABLE, SPAWNERS, Spawner
from .wsx_payload import SerializedWsxPayload

if TYPE_CHECKING:
    from .server import BaseServer
    from .types import ASGIApp, Message, Receive, Scope, Send

__all__ = ["KBusMixin"]

logger = logging.getLogger(__name__)

#: The lifespan messages after which the server may end the loop.
LIFESPAN_ENDINGS = frozenset({
    "lifespan.startup.failed", "lifespan.shutdown.complete", "lifespan.shutdown.failed"})

#: The routes of the ``server`` member an application's process may ask for:
#: ``server`` alone is a route of a mounted application (``kbus_call``).
PROCESS_ROUTES = frozenset({SERVER_MEMBER, *(f"{SERVER_MEMBER}.{route}" for route in (
    "configuration", "joined", "spa_push", "send_message", "applications_broadcast",
    "application_failed"))})

#: The ceilings that ``transport_limits`` reads on both sides of the bus.
KAJENN_VARIABLES = ("KAJENN_FRAME_MAX_BYTES", "KAJENN_HTTP_MAX_BODY_BYTES")

#: Seconds a joined process has to confirm it forgot a credential.
FORGET_CREDENTIALS_TIMEOUT = 5.0


class KBusMixin(KBusServiceMixin):
    """KajennBus capability mixin, composed BEFORE a server class.

    Constructor kwargs peeled here: ``kbus_source`` — the ``config.py`` of this
    server, whose folder the spawned processes may import from; ``kbus`` — the ``server.kbus``
    options (``address``, ``external_address``, ``limits``) of the dispatcher started for the
    external applications.
    """

    def __init__(self, **kwargs: Any) -> None:
        self.kbus_source: str | None = kwargs.pop("kbus_source", None)
        self.kbus_options: dict[str, Any] = kwargs.pop("kbus", None) or {}
        super().__init__(**kwargs)
        self._kbus_dispatcher: kbus.Dispatcher | None = None
        self._kbus_address: str | None = None
        self._kbus_socket_dir: str | None = None
        self._kbus_stopping = False
        self._kbus_spawners: dict[str, Spawner] = {}
        self._kbus_pids: dict[str, int] = {}
        self._external_streams: dict[str, set[asyncio.Timeout]] = {}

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

        async def forget_in(code: str) -> None:
            secret = self.kbus_dispatcher.secrets.get(code)
            try:
                async with asyncio.timeout(FORGET_CREDENTIALS_TIMEOUT):
                    await self.kbus_member.call(f"{code}.forget_credentials", kbus.Message(meta))
            except kbus.RemoteError:
                self._relaunch_unconfirmed(code, secret, "unresponsive")
            except kbus.Error:
                self._relaunch_unconfirmed(code, secret, "lost")
            except TimeoutError:
                self.event_metrics.record_kbus_timeout(code, "forget_credentials")
                self._relaunch_unconfirmed(code, secret, "unresponsive")

        await asyncio.gather(*(forget_in(code) for code in list(self.kbus_pids)))

    def _relaunch_unconfirmed(self, code: str, secret: str | None, cause: str) -> None:
        """Relaunch ``code`` for ``cause`` when ``secret`` is still that of its joined process.

        Every start has a secret of its own: another one says that the process
        was already replaced. A pid does not say it: each container has its own.
        """
        if code in self.kbus_pids and self.kbus_dispatcher.secrets.get(code) == secret:
            del self.kbus_pids[code]
            self._relaunch(code, cause)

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
                try:
                    await self.start_external(app)
                except ConfigError as failure:
                    logger.error("application %r stays disabled: %s", code, failure)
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
        """Start the process of an external application, at boot or added later.

        ``RuntimeError`` when the server started no dispatcher: only a server
        that declared an external application at boot listens for joins.
        ``ConfigError`` when its configuration cannot travel to the process.
        """
        if self.kbus_dispatcher is None:
            raise RuntimeError("this server started no KajennBus dispatcher: an external "
                               "application must be declared at boot")
        spawner = self.kbus_spawners.get(app.spawner)
        if spawner is None:
            spawner = self.kbus_spawners[app.spawner] = SPAWNERS[app.spawner](
                folders=self._import_folders(), shutdown_timeout=self.shutdown_timeout_seconds,
                on_exit=self._relaunch_role)
        await spawner.ensure(f"application:{app.code}", **self._launch_options(app))

    def _import_folders(self) -> list[str]:
        """The folder of ``config.py`` and the working directory, where this server imports from them."""
        folders = [os.path.realpath(os.curdir)]
        if self.kbus_source is not None:
            folders.insert(0, str(Path(self.kbus_source).resolve().parent))
        imported = {os.path.realpath(folder) for folder in sys.path}
        return [folder for folder in dict.fromkeys(folders) if folder in imported]

    def _launch_options(self, app: Any) -> dict[str, Any]:
        """The ``url`` and the ``environment`` of a new process of ``app``.

        Read from the live configuration, at the start and at every relaunch.
        """
        names = {*KAJENN_VARIABLES, *variable_names(self.config, app.code),
                 *app.environment_names}
        environment = {name: os.environ[name] for name in names if name in os.environ}
        environment[OPTIONS_VARIABLE] = json.dumps({
            "limits": dataclasses.asdict(self.kbus_options.get("limits") or kbus.Limits()),
            "cafile": self.kbus_options.get("cafile")})
        return {"url": self._mint_url(app.code), "environment": environment}

    def _mint_url(self, code: str) -> str:
        """A fresh URL for the process of ``code``; the previous token stops admitting.

        Its location is the ``external_address`` of ``server.kbus`` when declared.
        """
        token = secrets.token_hex(32)
        self.kbus_dispatcher.secrets[code] = token
        address = self.kbus_options.get("external_address") or self.kbus_address
        scheme, _, location = address.partition("://")
        return f"{scheme}://{code}:{token}@{location}"

    async def _member_lost(self, name: str, reason: Exception | None) -> None:
        """Hand a joined external member that disconnected back to its spawner."""
        if self.kbus_pids.pop(name, None) is not None and not self.kbus_stopping:
            self._relaunch(name, "lost")

    def _relaunch_role(self, role: str) -> None:
        """Hand a role whose process ended unrequested back to its spawner.

        A process with no pid recorded never joined: it is also counted as a
        start failure in ``event_metrics``.
        """
        code = role.partition(":")[2]
        if self.kbus_pids.pop(code, None) is None:
            self.event_metrics.record_start_failure(code)
        self._relaunch(code, "exited")

    def _relaunch(self, code: str, cause: str) -> None:
        """Ask the spawner of ``code`` to ensure it again with a new URL, counting ``cause``.

        An application being removed, or already gone, is not started again.
        """
        if code not in self.applications or self.application_state(code)[1] == REMOVING:
            return
        self.event_metrics.record_restart(code, cause)
        app = self.external_applications[code]
        self.kbus_spawners[app.spawner].relaunch(
            f"application:{code}", mint=lambda: self._launch_options(app))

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

        ``meta["broadcast_hooks"]``, ``meta["serves_websocket"]``,
        ``meta["uses_session_websocket"]`` and ``meta["uses_spa_visits"]`` — what
        the class of its application offers — are kept on the mount: the server
        does not read them from the class, which it may not have.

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
        hooks = meta.get("broadcast_hooks")
        if not (isinstance(hooks, list) and all(isinstance(name, str) for name in hooks)):
            raise kbus.Refused(
                f"application {code!r} refused: broadcast_hooks is not a list of strings")
        for name in ("serves_websocket", "uses_session_websocket", "uses_spa_visits"):
            if not isinstance(meta.get(name), bool):
                raise kbus.Refused(f"application {code!r} refused: {name} is not a bool")
        app = self.external_applications[code]
        try:
            self.claim_well_known(app, presented["well_known"], presented["default_well_known"])
        except ValueError as exc:
            raise kbus.Refused(f"application {code!r} refused: {exc}") from exc
        self.kbus_spawners[app.spawner].joined(f"application:{code}")
        self.kbus_pids[code] = meta["pid"]
        app.mark_joined(meta)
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
        """The handler of the ``server`` member: a call to a route of an
        application, or one of the ``PROCESS_ROUTES`` a process asks for.

        ``application_failed`` removes the application of the process that
        sent it. The answer says that the removal started: the removal is a
        task of its own, which goes on when the answer is lost.

        A call to a route of the application that sent it is not served here:
        the answer is ``meta={"own_path": <path>}`` and the process serves it.

        ``reply`` is ``None`` for a send: the message is served, nothing answers.
        """
        route, code = message.meta["route"], message.meta["from"]
        if route == "configuration":
            answer = self._application_configuration(code, message.meta)
        elif route == "joined":
            self._external_joined(code, message.meta)
            answer = kbus.Message()
        elif route == "application_failed":
            self.begin_removal(code, failed=True)
            answer = kbus.Message()
        elif route == "spa_push":
            meta = message.meta
            delivered = await deliver_page_message(
                cast("BaseServer", self), code, meta["cid"], meta["user"], meta["page_id"],
                meta["path"], message.payload.decode() if message.payload else None)
            answer = kbus.Message({"delivered": delivered})
        elif route == "send_message":
            meta = message.meta
            delivered = await self.send_serialized_message(
                meta["page_id"], meta["path"],
                SerializedWsxPayload(message.payload.decode() if meta["data"] else None))
            answer = kbus.Message({"delivered": delivered})
        elif route == "applications_broadcast":
            answer = await self._serve_broadcast(message)
        else:
            own_path = None if reply is None else self._path_in_the_caller(message)
            answer = (await self.serve_kbus_message(message) if own_path is None
                      else kbus.Message({"own_path": own_path}))
        if reply is not None:
            await reply.send(answer)

    def _application_configuration(self, code: str, meta: dict[str, Any]) -> kbus.Message:
        """The configuration of the application ``code``, for its process.

        A process that speaks another ``PROTOCOL`` is refused before it
        receives anything; the log names the version of kajenn on both sides.
        """
        if meta.get("protocol") != PROTOCOL:
            logger.error("application %r: its process speaks protocol %s (kajenn %s), this server "
                         "speaks protocol %s (kajenn %s)", code, meta.get("protocol"),
                         meta.get("version"), PROTOCOL, version("kajenn"))
            raise kbus.Refused(f"this server speaks protocol {PROTOCOL}")
        return kbus.Message({}, dump_configuration(self.config, code))

    async def _serve_broadcast(self, message: kbus.Message) -> kbus.Message:
        """Run ``applications_broadcast`` for the process of an application.

        ``meta["collect"]`` says that the caller has an ``on_error``: the
        failures travel back in the answer. The hooks of ``BaseApplication``
        belong to the server, which alone starts and stops the applications:
        they are refused.
        """
        name = message.meta["method"]
        if is_broadcast_hook(BaseApplication, name):
            raise kbus.Refused(f"only the server calls {name} on the applications")
        call = from_tytx(message.payload.decode(), "json")
        failures: list[list[str]] = []

        def collect(code: str, failure: Exception) -> None:
            failures.append([code, failure_text(failure)])

        answers = await self.applications_broadcast(
            name, *call["args"], on_error=collect if message.meta["collect"] else None,
            reverse=call["reverse"], **call["kwargs"])
        return kbus.Message({}, to_tytx(
            {"answers": [list(answer) for answer in answers], "failures": failures}, "json").encode())

    def _path_in_the_caller(self, message: kbus.Message) -> str | None:
        """The path a call has in the application that sent it, when the demux picks that one.

        ``None`` when another application serves the call, or none does. The
        caller then serves its own route: forwarded back, the call would wait
        for one of the ``max_calls`` places that the requests waiting for its
        answer hold.
        """
        path = message.meta["path"]
        app, scope = self.demux({"type": "http", "path": path, "query_string": b""})
        own_path: str = scope["path"]
        return own_path if app is self.external_applications.get(message.meta["from"]) else None

    def _serving_application(
        self, scope: Scope, own_path: str | None = None  # noqa: ARG002
    ) -> tuple[ASGIApp, Scope]:
        """What the demux of the server picks."""
        return self.demux(scope)

    def _goes_to_parent(self, path: str) -> bool:  # noqa: ARG002
        """Never: this is the server."""
        return False
