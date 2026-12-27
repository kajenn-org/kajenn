"""A classic raw socket resolves each call in the primary, including after logout."""
import asyncio

import pytest

from kajenn import Avatar
from tests.external_site import write_site
from tests.storage_support import add_user

from .test_external_application import running
from .test_external_application_websocket import Socket
from .test_external_parity import bearer
from .test_revocation_across_processes import RECIPE, audit_key

HANDLER = '''
from kajenn.exceptions import HTTPException


class Classic(Billing):
    async def serve_websocket(self, scope, receive, send):
        assert (await receive())["type"] == "websocket.connect"
        for key, value in scope["headers"]:
            assert key.lower() not in (b"authorization", b"proxy-authorization")
            assert key.lower() != b"cookie" or b"session_id=" not in value
        await send({"type": "websocket.accept"})
        while True:
            event = await receive()
            if event["type"] == "websocket.disconnect":
                return
            query = dict(scope)
            if event["text"]:
                query["kajenn.socket_ref"] = event["text"]
            try:
                avatar = await self.server.socket_identity(self, query)
                result = ("anonymous" if avatar is None else
                          avatar.identity + ("-admin" if "admin" in avatar.tags else "-user"))
            except HTTPException:
                result = "denied"
            await send({"type": "websocket.send", "text": result})
'''


def classic_site(tmp_path):
    path = tmp_path / "config.py"
    source = RECIPE.replace("AUTH_CLASS", "AuthApplicationBase").replace(
        "SERVER", "self.server_section(cfg)").replace("class Local", HANDLER + "\nclass Local")
    source = source.replace("app_class=Billing,", "app_class=Classic,").replace(
        'apps.application(code="local", app_class=Local)',
        'apps.application(code="second", app_class=Classic, spawner="subprocess")')
    write_site(path, source)
    return str(path)


async def connect(server, session, code="billing", headers=()):
    for _ in range(500):
        if server.is_enabled(code):
            break
        await asyncio.sleep(0.01)
    assert server.is_enabled(code)
    socket = Socket(server, f"/{code}/store")
    socket.scope["headers"].append((b"cookie", f"other=ok; session_id={session.token}".encode()))
    socket.scope["headers"].extend(headers)
    assert (await socket.open())["type"] == "websocket.accept"
    return socket


async def identity(socket, ref=""):
    await socket.say(ref)
    return (await socket.next())["text"]


async def close(socket):
    await socket.incoming.put({"type": "websocket.disconnect", "code": 1000})
    await asyncio.wait_for(socket.task, 5)


@pytest.mark.parametrize("end", ["logout", "expiry"])
async def test_live_socket_follows_session_and_permissions(tmp_path, end):
    async with running(classic_site(tmp_path)) as server:
        add_user(server, "ann", ["admin"])
        session = server.session_store.create(Avatar("ann"))
        socket = await connect(server, session)
        try:
            assert await identity(socket) == "ann-admin"
            for tags, expected in [(["reader"], "ann-user"), (["admin"], "ann-admin")]:
                add_user(server, "ann", tags)
                await server.forget_credentials_everywhere()
                assert await identity(socket) == expected
            if end == "logout":
                server.session_store.delete(session.id)
            else:
                session.meta["last_access"] = 0
            assert await identity(socket) == "anonymous"
        finally:
            await close(socket)


async def test_header_wins_and_references_cannot_cross_apps_or_outlive_streams(tmp_path):
    async with running(classic_site(tmp_path)) as server:
        add_user(server, "ann", ["reader"])
        session = server.session_store.create(Avatar("ann"))
        key, _ = audit_key(server)
        first = await connect(server, session, headers=bearer(key))
        second = await connect(server, session, "second")
        contexts = server.applications["billing"]._socket_contexts
        try:
            assert await identity(first) == "audit-admin"
            assert await identity(second) == "ann-user"
            ref, = contexts
            assert await identity(second, ref) == "denied"
            assert await identity(second) == "ann-user"
        finally:
            await close(first)
            await close(second)
        assert not contexts
        new = await connect(server, session, headers=bearer("invalid"))
        try:
            assert await identity(new, ref) == "denied"
            assert await identity(new) == "denied"
        finally:
            await close(new)


async def test_disconnect_while_authentication_is_in_flight(tmp_path, monkeypatch):
    import kbus

    async with running(classic_site(tmp_path)) as server:
        session = server.session_store.create()
        socket = await connect(server, session)
        proxy = server.applications["billing"]
        (ref, (connection, _)), = proxy._socket_contexts.items()
        with pytest.raises(kbus.Refused):
            await proxy.resolve_socket_identity(ref, "wrong-connection")
        entered = asyncio.Event()
        resume = asyncio.Event()

        async def late_identity(*args):
            entered.set()
            await resume.wait()
            return Avatar("late", ["admin"])

        monkeypatch.setattr(server, "socket_identity", late_identity)
        pending = asyncio.create_task(proxy.resolve_socket_identity(ref, connection))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await close(socket)
        finally:
            resume.set()
        with pytest.raises(kbus.Refused):
            await pending
