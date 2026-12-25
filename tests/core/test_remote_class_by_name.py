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

"""A remote application whose package is not installed with the server (kajenn#198).

The recipe names its class as text and the server never imports it: what the
server needs to know of the class arrives when the process joins. The process
can be on another machine, thus it is told an address that it can reach, and
its pid does not identify it.
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any
from uuid import uuid4

import kbus
import pytest

from kajenn import kbus_mixin
from kajenn.spawner import SPAWNERS
from tests.external_site import TEMPLATES

from .test_external_application import running
from .test_external_application_websocket import Socket
from .test_remote_process_border import ByHand, ask, member_of, until

PACKAGE = '''
import os

from genro_routes import route

from kajenn import DbHandlerBase, RoutedApplication, broadcast_hook


class Handler(DbHandlerBase):
    def __init__(self, server):
        super().__init__(server)
        self.params = {}

    def add_database(self, name, params):
        self.params[name] = params

    def take(self, name, call):
        return {"name": name, **self.params[name]}

    def release(self, call):
        pass


class Shop(RoutedApplication):
    mount = "from-the-class"
    well_known = {"/.well-known/shop": "state"}

    @broadcast_hook
    def names_of(self, word):
        return [word, self.code]

    def not_a_hook(self):
        return "never"

    @route()
    def state(self):
        return {"pid": os.getpid(), "title": self.config("parameters.title"), "db": self.db}

    async def serve_websocket(self, scope, receive, send):
        await receive()
        await send({"type": "websocket.accept"})
        await send({"type": "websocket.send", "text": self.code})
        while (await receive())["type"] != "websocket.disconnect":
            pass
'''

RECIPE = TEMPLATES + '''

class Recipe(CONFIGURATION_TEMPLATES["default"]):
    def server_section(self, cfg):
        cfg.server()SERVER

    def applications_section(self, cfg):
        shop = cfg.applications().application(app_class="MODULE:Shop", DECLARATION)
        SECTIONS
'''

DECLARATION = 'code="shop", mount="store", spawner="subprocess"'


def site(folder: Any, declaration: str = DECLARATION, *, server: str = "",
         sections: str = "pass") -> tuple[str, str]:
    """Write the package and a recipe that only names it: ``(config, module)``."""
    module = f"package_{uuid4().hex}"
    (folder / f"{module}.py").write_text(PACKAGE)
    path = folder / "config.py"
    path.write_text(RECIPE.replace("DECLARATION", declaration).replace("SERVER", server)
                    .replace("SECTIONS", sections).replace("MODULE", module))
    sys.path.insert(0, str(folder))
    return str(path), module


def joined(pid: int = 1, **changes: Any) -> kbus.Message:
    return kbus.Message({
        "well_known": {}, "default_well_known": {}, "declared_tags": [], "system_users": [],
        "broadcast_hooks": [], "serves_websocket": False, "uses_session_websocket": False,
        "uses_spa_visits": False, "pid": pid, "started": True, **changes})


async def test_the_server_never_imports_the_class(tmp_path):
    config, module = site(tmp_path, sections=(
        'shop.parameters(title="from the recipe")\n'
        '        shop.databases(handler_class="MODULE:Handler")'
        '.database(code="default", dsn="own-dsn")'))
    async with running(config, wait=False) as server:
        assert await server.applications_broadcast("names_of", "w") == []
        await until(lambda: server.is_enabled("shop"))
        state = (await ask(server, "/store/state")).json
        assert state["title"] == "from the recipe"
        assert state["db"] == {"name": "shop:default", "dsn": "own-dsn"}
        assert (await ask(server, "/.well-known/shop")).json == state
        assert await server.applications_broadcast("names_of", "w") == [("shop", ["w", "shop"])]
        assert await server.applications_broadcast("not_a_hook") == []
        browser = Socket(server, "/store/anything")
        assert (await browser.open())["type"] == "websocket.accept"
        assert (await browser.next())["text"] == "shop"
        await browser.incoming.put({"type": "websocket.disconnect", "code": 1000})
        await browser.task
    assert module not in sys.modules


@pytest.mark.parametrize("declaration, missing", [
    ('code="shop", mount="store"', "spawner"),
    ('code="shop", spawner="subprocess"', "mount"),
])
async def test_the_recipe_says_what_the_server_cannot_read_in_the_class(
        tmp_path, declaration, missing):
    config, _ = site(tmp_path, declaration)
    with pytest.raises(ValueError, match=f"declare {missing}"):
        async with running(config, wait=False):
            pass


@pytest.mark.parametrize("changes", [
    {"broadcast_hooks": "names_of"}, {"broadcast_hooks": [1]}, {"serves_websocket": "yes"},
    {"uses_session_websocket": None}, {"uses_spa_visits": 1}])
async def test_a_malformed_declaration_is_refused(tmp_path, monkeypatch, changes):
    monkeypatch.setitem(SPAWNERS, "by_hand", ByHand)
    config, _ = site(tmp_path, DECLARATION.replace("subprocess", "by_hand"))
    async with running(config, wait=False) as server:
        member, address = member_of(server.kbus_spawners["by_hand"].urls[0], None)
        await member.connect(address)
        with pytest.raises(kbus.Refused):
            await member.call("server.joined", joined(**changes))
        assert not server.is_enabled("shop")
        await member.connected.close()


async def test_the_process_calls_the_external_address(tmp_path, monkeypatch):
    monkeypatch.setitem(SPAWNERS, "by_hand", ByHand)
    config, _ = site(tmp_path, DECLARATION.replace("subprocess", "by_hand"),
                     server='.kbus(external_address="wss://server.example:9443/kbus")')
    async with running(config, wait=False) as server:
        url = server.kbus_spawners["by_hand"].urls[0]
        assert url.startswith("wss://shop:") and url.endswith("@server.example:9443/kbus")


async def test_the_external_address_is_encrypted_or_local(tmp_path):
    config, _ = site(tmp_path, server='.kbus(external_address="ws://server:9443/kbus")')
    with pytest.raises(ValueError, match="external_address"):
        async with running(config, wait=False):
            pass


class Elsewhere(ByHand):
    """The processes of another machine: the test plays them, all with the same pid."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.environments: list[dict[str, str]] = []

    async def ensure(self, role: str, *, url: str, environment: dict[str, str]) -> None:
        await super().ensure(role, url=url, environment=environment)
        self.environments.append(environment)

    def relaunch(self, role: str, **options: Any) -> None:
        super().relaunch(role)
        self.urls.append(options["mint"]()["url"])


async def test_the_variables_of_the_machine_stay_on_it(tmp_path, monkeypatch):
    monkeypatch.setitem(SPAWNERS, "elsewhere", Elsewhere)
    config, _ = site(tmp_path, DECLARATION.replace("subprocess", "elsewhere"))
    async with running(config, wait=False) as server:
        received = set(server.kbus_spawners["elsewhere"].environments[0])
    assert not received & {"PATH", "HOME", "TMPDIR"}


async def test_a_process_that_leaves_during_a_revocation_is_replaced_once(tmp_path, monkeypatch):
    # The revocation and the lost connection both report the first process. The second
    # one has the same pid, as in containers: nothing replaces it.
    monkeypatch.setattr(kbus_mixin, "FORGET_CREDENTIALS_TIMEOUT", 0.5)
    monkeypatch.setitem(SPAWNERS, "elsewhere", Elsewhere)
    asked = asyncio.Event()

    async def leaves(message: kbus.Message, reply: Any) -> None:
        asked.set()
        await asyncio.sleep(0.3)
        await members[0].connected.close()

    async def stays(message: kbus.Message, reply: Any) -> None:
        await reply.send(kbus.Message())

    config, _ = site(tmp_path, DECLARATION.replace("subprocess", "elsewhere"))
    members = []
    async with running(config, wait=False) as server:
        spawner = server.kbus_spawners["elsewhere"]
        for handler in (leaves, stays):
            member, address = member_of(spawner.urls[-1], handler)
            members.append(member)
            await member.connect(address)
            await member.call("server.joined", joined())
            if handler is leaves:
                forgetting = asyncio.create_task(server.forget_credentials_everywhere())
                await asked.wait()
                await until(lambda: spawner.relaunched)
        await forgetting
        await asyncio.sleep(0.3)
        assert len(spawner.relaunched) == 1
        assert server.is_enabled("shop")
        await members[1].connected.close()
