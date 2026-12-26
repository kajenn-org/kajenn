# Copyright 2026 Softwell S.r.l.
# Licensed under the Apache License, Version 2.0.

"""The mount of an application that runs in another process.

``RemoteApplication`` is built by the server for every application declared
with ``spawner=``: it opens one kbus stream per http or WSK request, with an
``HttpRecord`` of the request as the opening message, to the member named
after the application code, writes the answer as its messages arrive, and
answers 503 while that process has not joined. When the real class defines
``serve_websocket``, a websocket on the mount opens one stream as well, and
every ASGI websocket event crosses it as one message, in both directions.

The mount is a transparent wire: the application receives a request as it
would in this process. Every header travels in the record and the child
authenticates on its own face, through the parent's authentication application
over the bus. Only the identity this process holds — the avatar of a session,
asked to the authentication application here, an avatar stamped on the scope
— travels as ``meta["auth"]``; the scope's channel, its
``kajenn.kbus`` flag and its ``genro.page_id``/``genro.reply_path`` travel as
``meta["channel"]``, ``meta["kbus"]`` and ``meta["genro"]``.

An application moves to its own process by adding ``spawner`` and nothing
else: every ``@broadcast_hook`` of the real class (``app_class``) is forwarded
by the mount to the spawned process with ``remote_call``: the server's
``applications_broadcast`` asks the mount for each hook at call time and the
mount answers with a call to ``remote_call``. The
methods this class defines itself stay local: ``on_startup`` waits for
``joined``, ``on_shutdown`` and ``plugin_configuration`` do nothing, because
the spawned process runs all three in its own lifespan. ``on_remove`` runs on
the real application, in the spawned process. ``declared_tags`` and
``system_users`` are those the spawned process presented at its last
``joined``, empty before it joins.

The kwargs of the declaration are split in two: ``PROXY_OPTIONS`` belong to
this mount, every other kwarg belongs to the real application, built in the
spawned process. The mount resolves ``code`` and ``mount`` as the real class
does, so both processes answer the same URLs.
"""

import asyncio
import json
import logging
import secrets
from collections.abc import Callable, Sequence
from typing import Any

import kbus
from genro_tytx import from_tytx, to_tytx

from .application import BaseApplication
from .spawner import cancel_and_wait
from .asgi_endpoint import BufferedAsgiEndpoint
from .exceptions import ExternalFailure, HTTPException, Redirect, failure_text
from ._http_metrics import ROUTE_SCOPE_KEY
from .http_record import HttpRecord
from .middleware.base import headers_dict
from .middleware.session import SessionMiddleware
from .response import Response
from .session.avatar import Avatar
from .spa_transport import prepare_visit
from .transport_limits import HttpBodyTooLarge, http_max_body_size

__all__ = ["PROXY_OPTIONS", "RemoteApplication", "avatar_auth", "avatar_from_auth",
           "failure_message", "raised_failure",
           "websocket_event", "websocket_message"]

#: The kwargs of an application declaration that belong to its proxy mount:
#: the spawned process builds the real application without them.
PROXY_OPTIONS = frozenset({
    "spawner", "worker_credential", "request_timeout", "max_calls", "mandatory",
    "environment_names"})


def avatar_auth(avatar: Avatar) -> dict[str, Any]:
    """The bus auth record ``{identity, group, tags}``, plus the data as TYTX json
    only when the avatar has any."""
    auth: dict[str, Any] = {
        "identity": avatar.identity, "group": avatar.group, "tags": list(avatar.tags)}
    if avatar.data:
        auth["data"] = to_tytx(avatar.data.as_dict(recursive=True), "json")
    return auth


def avatar_from_auth(auth: dict[str, Any] | None) -> Avatar | None:
    """Rebuild the bus caller with its group; a record without data leaves its data Bag empty."""
    if auth is None:
        return None
    avatar = Avatar(auth["identity"], auth["tags"], group=auth["group"])
    if "data" in auth:
        avatar.data.update(from_tytx(auth["data"], "json"))
    return avatar


def websocket_message(event: dict[str, Any]) -> kbus.Message:
    """One ASGI websocket event as one stream message.

    ``meta`` carries every key of the event but ``text`` and ``bytes``, with
    ``headers`` as ``[name, value]`` latin-1 text pairs; a text event has the
    UTF-8 text as payload and ``meta["text"] = True``, a bytes event the bytes
    and ``meta["bytes"] = True``.
    """
    meta = {key: value for key, value in event.items() if key not in ("text", "bytes")}
    if "headers" in meta:
        meta["headers"] = [[name.decode("latin-1"), value.decode("latin-1")]
                           for name, value in meta["headers"]]
    if event.get("text") is not None:
        meta["text"] = True
        return kbus.Message(meta, event["text"].encode())
    if event.get("bytes") is not None:
        meta["bytes"] = True
        return kbus.Message(meta, event["bytes"])
    return kbus.Message(meta)


def websocket_event(message: kbus.Message) -> dict[str, Any]:
    """The ASGI websocket event ``websocket_message`` turned into ``message``."""
    event = {key: value for key, value in message.meta.items() if key not in ("text", "bytes")}
    if "headers" in event:
        event["headers"] = [(name.encode("latin-1"), value.encode("latin-1"))
                            for name, value in event["headers"]]
    if message.meta.get("text"):
        event["text"] = message.payload.decode()
    elif message.meta.get("bytes"):
        event["bytes"] = message.payload
    return event


def failure_message(failure: Exception) -> kbus.Message:
    """An exception raised before the answer started, as one stream message.

    ``meta["failure"]`` carries the ``status``, ``detail`` and ``headers`` of
    an ``HTTPException`` (plus ``location`` for a ``Redirect``), or for any
    other exception only its ``"<type>: <message>"`` as ``detail``.
    """
    if not isinstance(failure, HTTPException):
        return kbus.Message({"failure": {"detail": failure_text(failure)}})
    record: dict[str, Any] = {
        "status": failure.status, "detail": failure.detail,
        "headers": [[name.decode("latin-1"), value.decode("latin-1")]
                    for name, value in failure.headers]}
    if isinstance(failure, Redirect):
        record["location"] = failure.location
    return kbus.Message({"failure": record})


def raised_failure(record: dict[str, Any]) -> Exception:
    """The exception ``failure_message`` turned into ``record``.

    Anything but an ``HTTPException`` comes back as an ``ExternalFailure``
    carrying its ``"<type>: <message>"``.
    """
    if "status" not in record:
        return ExternalFailure(record["detail"])
    headers = [(name.encode("latin-1"), value.encode("latin-1"))
               for name, value in record["headers"]]
    if "location" in record:
        return Redirect(record["location"], record["status"], headers)
    return HTTPException(record["status"], record["detail"], headers)


class RemoteApplication(BaseApplication):
    """The mount of an application hosted in a spawned process, forwarding to
    the member named after its code."""

    #: Read by ``WsxConnection``: the answers this mount hands back were
    #: already adapted at the endpoint that produced them, so they travel on
    #: without a second conversion.
    forwards_payloads = True

    def __init__(self, *, app_class: type[BaseApplication] | str, spawner: str | None = None,
                 worker_credential: Any = None, request_timeout: float = 30.0, max_calls: int = 16,
                 mandatory: bool = False, environment_names: Sequence[str] = (),
                 **app_kwargs: Any) -> None:
        """Build the mount of an external application.

        Args:
            app_class: the real application class, built in the spawned process,
                or its name as text when the server does not import it:
                ``code`` and ``mount`` are then in ``app_kwargs``.
            spawner: the backend that starts the process (``"subprocess"``), or
                ``"prepared"`` when a platform starts it.
            worker_credential: what the recipe wrote as the secret that admits
                a prepared process. The mount keeps only that there is one:
                the server reads it from its configuration.
            request_timeout: seconds one forwarded call may take.
            max_calls: how many calls may be in flight at once.
            mandatory: whether the server can do none of its work without
                this application; a policy of the server, kept on the mount.
            environment_names: the variables of the environment of the server
                that the process receives, for the libraries that read it. The
                ones that an ``EnvResolver`` of its configuration reads are
                given without a declaration.
            app_kwargs: the real application's kwargs; only ``code`` and
                ``mount`` are read here, resolved against ``app_class`` the way
                ``BaseApplication`` resolves them.
        """
        if isinstance(app_class, str):
            code, mount = app_kwargs["code"], app_kwargs["mount"]
        else:
            code = app_kwargs.get("code", app_class.code) or app_class.__name__.lower()
            mount = app_kwargs.get("mount", app_class.mount)
        super().__init__(code=code, mount=mount, mandatory=mandatory)
        self.app_class = app_class
        self.spawner = spawner
        self.has_worker_credential = worker_credential is not None
        self.request_timeout = request_timeout
        self.max_calls = max_calls
        self.environment_names = environment_names
        self._slots = asyncio.Semaphore(max_calls)
        self._joined = asyncio.Event()
        self._declared_tags: list[dict[str, Any]] = []
        self._system_users: list[dict[str, Any]] = []
        self._broadcast_hooks: frozenset[str] = frozenset()
        self._socket_contexts: dict[str, tuple[Any, dict[str, Any]]] = {}
        self.uses_session_websocket = False
        self.uses_spa_visits = False

    @property
    def declared_tags(self) -> list[dict[str, Any]]:
        """The ``declared_tags`` the spawned process presented at its last ``joined``."""
        return self._declared_tags

    @property
    def system_users(self) -> list[dict[str, Any]]:
        """The ``system_users`` the spawned process presented at its last ``joined``."""
        return self._system_users

    def mark_joined(self, declarations: dict[str, Any]) -> None:
        """Record that the spawned process sent ``joined``, with its declarations.

        ``declarations`` are the words of ``joined``: this mount learns from
        them, and not from ``app_class``, the broadcast hooks of the real
        application and how it takes a websocket. ``started`` false says that
        its ``on_startup`` raised: ``on_startup`` of this mount waits for the
        next process.
        """
        self._declared_tags = declarations["declared_tags"]
        self._system_users = declarations["system_users"]
        self._broadcast_hooks = frozenset(declarations["broadcast_hooks"])
        self.uses_session_websocket = declarations["uses_session_websocket"]
        self.uses_spa_visits = declarations["uses_spa_visits"]
        if declarations["serves_websocket"]:
            self.serve_websocket = self._forward_websocket
        else:
            self.__dict__.pop("serve_websocket", None)
        if declarations["started"]:
            self._joined.set()
        else:
            self._joined.clear()

    async def on_startup(self) -> None:
        """Return once the spawned process has joined with its application started:
        then the server sends ``ready``."""
        await self._joined.wait()

    def on_shutdown(self) -> None:
        """Do nothing: the spawned process runs ``on_shutdown`` in its own lifespan."""

    async def on_remove(self) -> None:
        """Run ``on_remove`` on the real application, in the spawned process."""
        await self.server.remove_in_process(self.code)

    def plugin_configuration(self) -> None:
        """Do nothing: the spawned process runs ``plugin_configuration`` in its own lifespan."""

    def _broadcast_callable(self, name: str) -> Callable[..., Any] | None:
        """The callable the broadcast runs for the hook ``name``, or ``None``.

        A name this class defines itself stays local: its bound method when it
        is a broadcast hook (``on_shutdown``), else ``None``. Otherwise a
        broadcast hook that the spawned process declared in ``joined`` answers
        with a coroutine function that runs it there through ``remote_call``;
        any other name answers ``None``, and so does every name before the
        first ``joined``.
        """
        own = type(self).__mro__[:type(self).__mro__.index(BaseApplication)]
        if any(name in vars(klass) for klass in own):
            return super()._broadcast_callable(name)
        if name not in self._broadcast_hooks:
            return None

        async def remote(*args: Any, **kwargs: Any) -> Any:
            return await self.remote_call(name, *args, **kwargs)

        return remote

    async def remote_call(self, method_name: str, *args: Any, **kwargs: Any) -> Any:
        """Run ``method_name`` on the application hosted in the spawned process.

        The spawned process is the one this mount forwards to, where the real
        ``app_class`` is built. A kbus call with the ``"remote_call"`` label
        carries the name in ``meta["method"]`` and ``args``/``kwargs`` as TYTX
        json; the process calls the method, sync or async, on its application
        and answers with the result, which comes back decoded from TYTX json.

        Returns:
            The result of the method in the spawned process.

        Raises:
            kbus.NoSuchMember: the process has not joined: its application may
                not have started.
            TimeoutError: no answer within ``request_timeout``; counted in
                ``server.event_metrics`` as a ``remote_call`` timeout.
            kbus.Error: the process is not reachable, or the method raised
                there (``kbus.RemoteError``).
        """
        if self.code not in self.server.kbus_pids:
            raise kbus.NoSuchMember(f"application {self.code!r} has not joined")
        payload = to_tytx({"args": list(args), "kwargs": kwargs}, "json").encode()
        try:
            async with asyncio.timeout(self.request_timeout):
                reply = await self.server.kbus_member.call(
                    f"{self.code}.remote_call", kbus.Message({"method": method_name}, payload))
        except TimeoutError:
            self.server.event_metrics.record_kbus_timeout(self.code, "remote_call")
            raise
        return from_tytx(reply.payload.decode(), "json")

    async def __call__(self, scope, receive, send) -> None:
        """Forward one request to the member and write its answer as it streams.

        A body over the policy ceiling or the kbus frame limit answers 413, an
        error reply answers 502, a process that has not joined, a lost link, a
        process that dies before its first message or a first message slower
        than ``request_timeout`` answers 503; that timeout is also counted in
        ``server.event_metrics`` as an ``http_forward`` timeout. Once the
        answer started, a failure ends it without its terminal body.
        A client that disconnects while the body is being read ends the call
        silently. An exception the application raised before its answer
        started is raised again here, so the middleware of this process answers
        it as it answers an application of its own.

        Raises:
            ValueError: the scope is not ``http``.
        """
        if scope["type"] != "http":
            raise ValueError("a remote application forwards http scopes; websockets go "
                             "through serve_websocket")
        try:
            await self._forward(scope, receive, send)
            return
        except (kbus.FrameTooLarge, HttpBodyTooLarge):
            status, text = 413, "Request too large"
        except (kbus.NoSuchMember, kbus.LinkLost):
            status, text = 503, "Remote application unavailable"
        except TimeoutError:
            self.server.event_metrics.record_kbus_timeout(self.code, "http_forward")
            status, text = 503, "Remote application unavailable"
        except kbus.Error:
            status, text = 502, "Remote application failed"
        await self._send_local_response(status, text, scope, receive, send)

    async def _forward(self, scope, receive, send) -> None:
        """Open a stream to the member with the request and relay its answer.

        ``request_timeout`` bounds the wait for a ``max_calls`` slot and for
        the first message of the answer, together; never the length of the answer.
        The ``route_name`` of the first message, ``""`` when absent, is written
        under ``"kajenn.route"`` in ``scope``, read by the server's ``http_metrics``.
        """
        held = False
        try:
            async with asyncio.timeout(self.request_timeout) as deadline:
                await self._slots.acquire()
                held = True
                body = bytearray()
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    if len(body) + len(chunk) > http_max_body_size():
                        await self._send_local_response(
                            413, "Request too large", scope, receive, send)
                        return
                    body.extend(chunk)
                    if not message.get("more_body", False):
                        break
                meta: dict[str, Any] = {"format": "http"}
                if self.server is not None and self.uses_spa_visits:
                    meta["spa_visit"] = await prepare_visit(self.server, self.code, scope)
                avatar = await self._trusted_avatar(scope)
                if avatar is not None:
                    meta["auth"] = avatar_auth(avatar)
                if "kajenn.channel" in scope:
                    meta["channel"] = scope["kajenn.channel"]
                if "kajenn.kbus" in scope:
                    meta["kbus"] = True
                genro = {key: scope[f"genro.{key}"] for key in ("page_id", "reply_path")
                         if f"genro.{key}" in scope}
                if genro:
                    meta["genro"] = genro
                record = HttpRecord().encode_request(
                    {**scope,
                     "headers": self._without_session_cookie(scope["headers"])},
                    bytes(body))
                started = False
                try:
                    async with self.server.open_external(
                            self.code, kbus.Message(meta, record)) as stream:
                        head = await anext(stream, None)
                        if head is None:
                            raise kbus.LinkLost("the answer ended before it started")
                        scope[ROUTE_SCOPE_KEY] = head.meta.get("route_name", "")
                        if "failure" in head.meta:
                            head.meta["failure"]["headers"] = self._without_session_set_cookie(
                                head.meta["failure"].get("headers", []))
                            raise raised_failure(head.meta["failure"])
                        deadline.reschedule(None)
                        self._slots.release()
                        held = False
                        started = True
                        await self._relay(head, stream, scope, receive, send)
                except kbus.Aborted as aborted:
                    if not started:
                        raise kbus.LinkLost(aborted.reason) from aborted
                except kbus.Error:
                    if not started:
                        raise
        finally:
            if held:
                self._slots.release()

    def _without_session_cookie(self, headers: Any) -> list[tuple[bytes, bytes]]:
        """The headers of a request without the cookie of the server's session.

        The session stays in this process: the token would let the spawned
        process act as the browser. Every other cookie travels.
        """
        layer = self.server.get_middleware(SessionMiddleware)
        return list(headers) if layer is None else layer.without_cookie(headers)

    def _without_session_set_cookie(self, headers: list[list[str]]) -> list[list[str]]:
        """The headers of an answer without a ``Set-Cookie`` of the server's session cookie."""
        layer = self.server.get_middleware(SessionMiddleware)
        return headers if layer is None else layer.without_set_cookie(headers)

    async def _relay(self, head, stream, scope, receive, send) -> None:
        """Write the answer: the start from ``head``, then one body per message.

        Each message carries the ``more_body`` its application sent, so a
        buffered answer stays one closing body and a chunked one stays chunked.
        The client leaving aborts the stream, except on a ``WSK`` scope, whose
        ``receive`` never reports it; a stream that fails ends the answer
        without its terminal body. A cancellation of the relay's own task
        cancels both tasks, retrieves their outcomes and propagates.
        """
        await send({"type": "http.response.start", "status": head.meta["status"],
                    "headers": [(name.encode("latin-1"), value.encode("latin-1"))
                                for name, value in self._without_session_set_cookie(
                                    head.meta["headers"])]})

        async def forward() -> None:
            async for chunk in stream:
                await send({"type": "http.response.body", "body": chunk.payload,
                            "more_body": chunk.meta["more_body"]})

        async def client_left() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass

        forwarding = asyncio.create_task(forward())
        waiting = {forwarding}
        if scope.get("method") != "WSK":
            leaving = asyncio.create_task(client_left())
            waiting.add(leaving)
        completed = False
        try:
            await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
            if not forwarding.done():
                return
            failure = forwarding.exception()
            if isinstance(failure, kbus.Error):
                return
            if failure is not None:
                raise failure
            completed = True
        finally:
            for task in waiting:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*waiting, return_exceptions=True)
            if completed:
                await stream.close()

    async def resolve_socket_identity(self, ref: str, connection_id: Any) -> dict[str, Any] | None:
        """Only the currently attached process can query its still open streams."""
        context = self._socket_contexts.get(ref)
        if context is None or context[0] != connection_id or connection_id is None:
            raise kbus.Refused("inactive socket")
        try:
            avatar = await self.server.socket_identity(self, context[1])
        except HTTPException:
            raise kbus.Refused("socket authentication failed") from None
        if (self._socket_contexts.get(ref) is not context
                or self.server.applications.get(self.code) is not self
                or self.server.refusal(self) is not None):
            raise kbus.Refused("inactive socket")
        return avatar_auth(avatar) if avatar is not None else None

    async def _forward_websocket(self, scope, receive, send) -> None:
        """Carry one websocket to the member: every event, both directions.

        The stream opens with a websocket scope record; the client's events
        cross it until the client disconnects, then this direction closes. The
        application's events reach the client until the process closes its
        direction. A process that has not joined, dies or fails closes the
        client's socket with code 1011. A client event over the frame limit of
        the KajennBus ends the bridge: the client's socket closes with code
        1009 and the application receives ``websocket.disconnect``.
        """
        headers = self._without_session_cookie(scope["headers"])
        record = HttpRecord().encode_websocket({
            **scope, "headers": [(k, v) for k, v in headers
                                 if k.lower() not in (b"authorization", b"proxy-authorization")]})
        ref = secrets.token_urlsafe(24)
        client_open = True
        application_closed = False
        failure_code = 1011

        async def to_application(stream) -> None:
            nonlocal client_open, failure_code
            while True:
                event = await receive()
                if event["type"] == "websocket.disconnect":
                    self._socket_contexts.pop(ref, None)
                try:
                    await stream.send(websocket_message(event))
                except kbus.FrameTooLarge as too_large:
                    logging.getLogger(__name__).warning(
                        "websocket %s closed: a client message does not cross the KajennBus: %s",
                        scope["path"], too_large)
                    failure_code = 1009
                    await stream.refuse(too_large)
                    return
                except kbus.Error:
                    return
                if event["type"] == "websocket.disconnect":
                    client_open = False
                    await stream.close()
                    return

        try:
            meta: dict[str, Any] = {"format": "websocket"}
            if self.uses_session_websocket:
                meta["spa_visit"] = scope["kajenn.spa_visit"]
                if scope["auth"] is not None:
                    meta["auth"] = avatar_auth(scope["auth"])
            else:
                connection = self.server.kbus_dispatcher.connection_id(self.code)
                self._socket_contexts[ref] = (connection, scope)
                meta["socket_ref"] = ref
            async with self.server.open_external(self.code, kbus.Message(meta, record)) as stream:
                forwarding = asyncio.create_task(to_application(stream))
                try:
                    async for message in stream:
                        if "headers" in message.meta:
                            message.meta["headers"] = self._without_session_set_cookie(
                                message.meta["headers"])
                        event = websocket_event(message)
                        if event["type"] == "websocket.close":
                            self._socket_contexts.pop(ref, None)
                        await send(event)
                        if event["type"] == "websocket.close":
                            application_closed = True
                    await stream.close()
                except BaseException:
                    forwarding.cancel()
                    await asyncio.gather(forwarding, return_exceptions=True)
                    raise
                await cancel_and_wait(forwarding)
        except kbus.Error:
            if client_open and not application_closed:
                await send({"type": "websocket.close", "code": failure_code})

        finally:
            self._socket_contexts.pop(ref, None)

    async def _trusted_avatar(self, scope) -> Any:
        """The identity this process vouches for, or ``None``.

        An avatar already on the scope (a stamping middleware) or, without an
        ``Authorization`` header, the avatar of the session's root identity
        (``server.authenticate``): the session store lives here and the child
        cannot read it. A header is never verified here: it travels in the
        record and the child verifies it on its own face.
        """
        if scope.get("auth") is not None:
            return scope["auth"]
        if headers_dict(scope).get("authorization"):
            return None
        return await self.server.authenticate(scope)

    async def _send_local_response(self, status, text, scope, receive, send) -> None:
        """Write an answer this mount built itself, as a JSON string.

        A ``WSK`` scope gets the answer through ``BufferedAsgiEndpoint``, so it
        reaches the browser in the same json shape a forwarded answer has.
        """
        response = Response(content=json.dumps(text), status_code=status,
                            media_type="application/json")
        if scope.get("method") == "WSK":
            result = await BufferedAsgiEndpoint(response).serve(scope, b"")
            response = Response(content=result["body"], status_code=result["status"],
                                headers=result["headers"])
        await response(scope, receive, send)
