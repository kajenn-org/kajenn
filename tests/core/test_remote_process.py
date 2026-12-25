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

"""What an application finds in its own process, and what that process receives (kajenn#198).

The process of a remote application is not a server: ``python -m kajenn.remote``
builds one application over the configuration the server sends. The first tests
run the same application in process and in its own process and compare the
answers. The others state what differs: the applications it does not see, the
environment it does not inherit, the configuration it takes from nobody but the
server.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket as sockets
import ssl
import sys
from importlib import import_module
from pathlib import Path
from typing import Any

import kbus
import pytest
import trustme
from genro_bag.resolvers import EnvResolver

from kajenn import AsgiServer
from kajenn.spawner import SPAWNERS, SubprocessSpawner
from kajenn.wsx import WsxEnvelope
from tests.conftest import start_server
from tests.external_site import write_site

from .test_external_application import command_line, running
from .test_external_application_websocket import Socket
from .test_remote_process_border import ADMIN, ByHand, Client, answers, ask, member_of, until

RECIPE = '''
import asyncio
import os
import sys

from genro_bag.resolvers import EnvResolver
from genro_routes import RoutingClass, route

from kajenn import DbHandlerBase, RoutedApplication, broadcast_hook
from kajenn.config.templates import CONFIGURATION_TEMPLATES
from kajenn.exceptions import KBusCallError
from kajenn.streaming import StreamingResponse


class Handler(DbHandlerBase):
    def __init__(self, server):
        super().__init__(server)
        self.params = {}
        self.opened = False

    def add_database(self, name, params):
        self.params[name] = params

    async def open(self):
        self.opened = True

    def take(self, name, call):
        return {"name": name, "opened": self.opened, **self.params[name]}

    def release(self, call):
        pass


class Channel(RoutingClass):
    @route(channel_channels="wsx")
    def openchannel(self):
        return {}


class Shop(RoutedApplication):
    well_known = {"/.well-known/shop": "seen"}

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.route.add_branches({"name": "_wsx", "instance": Channel()})

    async def on_startup(self):
        for _ in range(200):  # local answers 503 until it has started
            try:
                self.greeting = await self.server.kbus_call("/local/ping", {})
                break
            except KBusCallError:
                await asyncio.sleep(0.02)
        await asyncio.sleep(STARTUP_DELAY)

    @broadcast_hook
    def names_of(self, word):
        return [word, self.code]

    @broadcast_hook
    def fails_in_shop(self):
        raise LookupError("not here")

    @route()
    def seen(self, _request=None, **kwargs):
        scope = _request.scope
        return {"path": scope["path"], "raw_path": scope["raw_path"].decode(),
                "root_path": scope["root_path"], "query": scope["query_string"].decode(),
                "headers": [[n.decode(), v.decode()] for n, v in scope["headers"]]}

    @route()
    def state(self):
        return {"pid": os.getpid(), "title": self.config("parameters.title"),
                "environment": sorted(os.environ), "modules": sorted(sys.modules)}

    @route()
    def greeted(self):
        return self.greeting

    @route()
    def double(self, n):
        return int(n) * 2

    @route()
    async def own_route(self):
        return await self.server.kbus_call(f"/{self.code if self.mount is None else self.mount}/double",
                                           {"n": 4})

    @route()
    async def together(self, parties, path):
        gate = self.__dict__.setdefault("gate", asyncio.Barrier(int(parties)))
        await gate.wait()
        return await self.server.kbus_call(path, {"n": 4})

    @route()
    async def status_of(self, path, timeout=None):
        try:
            await self.server.kbus_call(path, {"n": 4}, timeout=timeout and float(timeout))
        except KBusCallError as failed:
            return failed.status
        except TimeoutError:
            return "timeout"
        return 200

    @route()
    async def slow(self, n=None):
        await asyncio.sleep(30)

    @route()
    def in_flight(self):
        return self.server.requests.in_flight

    @route()
    async def post_own(self, path):
        await self.server.kbus_post(path, {"n": 4})

    @route()
    def count(self, n=None):
        self.counted = getattr(self, "counted", 0) + (1 if n else 0)
        return self.counted

    @route()
    def services(self):
        async def on_loop():
            return "loop"

        server = self.server
        return {"own": self.db, "shared": self.get_db("main"), "url": server.external_url,
                "debug": server.debug, "loop": server.run_on_loop(on_loop()),
                "site": server.site_name, "enabled": server.is_enabled("shop")}

    @route()
    async def stored(self, text=None):
        node = self.server.storage.node("site:stored.txt")
        if text is not None:
            node.write_text(text)
        return node.read_text()

    @route()
    async def notify(self, page):
        return await self.server.send_message(page, "changed", {"n": 1, "text": "caf\\u00e9"})

    @route()
    async def ask_all(self, reverse=""):
        answers = await self.server.applications_broadcast("names_of", "w", reverse=bool(reverse))
        return [[code, result] for code, result in answers]

    @route()
    async def ask_all_failing(self):
        failed = []
        answers = await self.server.applications_broadcast(
            "fails_in_shop", on_error=lambda code, failure: failed.append(code))
        return {"failed": failed, "answered": [code for code, _ in answers]}

    @route()
    async def stop_all(self):
        await self.server.applications_broadcast("on_shutdown")

    @route()
    def others(self):
        try:
            return sorted(self.server.applications)
        except RuntimeError as refused:
            return str(refused)

    @route()
    def imported(self, name):
        return __import__(name).__file__

    @route()
    def forever(self):
        async def chunks():
            while True:
                yield b"tick"
                await asyncio.sleep(0.02)
        return StreamingResponse(chunks(), media_type="text/plain")


class Local(RoutedApplication):
    @broadcast_hook
    def names_of(self, word):
        return [word, self.code]

    @broadcast_hook
    def fails_in_shop(self):
        return "here"

    @route()
    def ping(self):
        return "pong"


class Recipe(CONFIGURATION_TEMPLATES["default"]):
    site_name = "shopsite"

    def server_section(self, cfg):
        server = cfg.server(external_url="https://shop.example.com", debug="sql")
        server.websocket(origins=EnvResolver("RESERVED_ORIGINS", default=""))

    def applications_section(self, cfg):
        cfg.databases(handler_class=Handler).database(code="main", dsn="main-dsn")
        apps = cfg.applications()
        shop = apps.application(code="shop", app_class=Shop, DECLARATION)
        shop.databases(handler_class=Handler).database(code="default", dsn="own-dsn")
        shop.parameters(title=EnvResolver("SHOP_TITLE", default="none"))
        local = apps.application(code="local", app_class=Local)
        local.parameters(key=EnvResolver("RESERVED_KEY", default="none"))
'''

SPAWNED = 'spawner="subprocess", request_timeout=5'
VARIABLES = {"SHOP_TITLE": "from-env", "RESERVED_KEY": "secret", "RESERVED_ORIGINS": "",
             "SERVER_ONLY": "secret"}


@pytest.fixture(autouse=True)
def environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in VARIABLES.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(SubprocessSpawner, "RELAUNCH_INTERVAL", 0.1)


def site(folder: Path, declaration: str = SPAWNED, *, mount: str = "store",
         startup_delay: float = 0) -> str:
    folder.mkdir(exist_ok=True)
    path = folder / "config.py"
    write_site(path, RECIPE.replace("DECLARATION", f'mount="{mount}", {declaration}')
               .replace("STARTUP_DELAY", repr(startup_delay)))
    return str(path)


async def ready(server: AsgiServer) -> None:
    await until(lambda: all(server.is_enabled(code) for code in server.applications), 20)


async def in_both(tmp_path: Path, scenario: Any, *, mount: str = "store",
                  spawned: str = SPAWNED) -> Any:
    """What ``scenario`` returns, the same for ``shop`` in process and in its own process."""
    results = []
    for name, declaration in (("inprocess", ""), ("external", spawned)):
        async with running(site(tmp_path / name, declaration, mount=mount), wait=False) as server:
            await ready(server)
            results.append(await scenario(server))
    assert results[0] == results[1]
    return results[1]


@pytest.mark.parametrize("mount", ["store", ""])
async def test_the_request_is_the_one_seen_in_process(tmp_path, mount):
    prefix = f"/{mount}" if mount else ""

    async def scenario(server):
        first = await ask(server, f"{prefix}/seen", query=b"a=1&a=2&n=caf%C3%A9",
                          headers=[(b"x-one", b"1"), (b"x-one", b"2")])
        encoded = Client(server, f"{prefix}/seen/")
        well_known = await ask(server, "/.well-known/shop", query=b"q=1")
        return [first.json, (await encoded.done()).json, well_known.json,
                (await ask(server, f"{prefix}/own_route")).json]

    # One request at a time is enough: a call to an own route takes no other place.
    spawned = f"{SPAWNED}, max_calls=1"
    first, _, well_known, own = await in_both(tmp_path, scenario, mount=mount, spawned=spawned)
    assert (first["path"], first["raw_path"]) == ("/seen", f"{prefix}/seen")
    assert (well_known["path"], well_known["raw_path"]) == ("/seen", "/.well-known/shop")
    assert own == 8


@pytest.mark.parametrize("mount", ["store", ""])
async def test_own_calls_do_not_wait_for_the_requests_that_make_them(tmp_path, mount):
    # As many requests as max_calls allows: each one makes its call when all are inside.
    prefix = f"/{mount}" if mount else ""
    paths = [f"{prefix}/double", "/.well-known/shop", "/local/ping"]

    async def scenario(server):
        answers = []
        for path in paths:
            query = f"parties=16&path={path}".encode()
            together = await asyncio.wait_for(asyncio.gather(*(
                ask(server, f"{prefix}/together", query=query) for _ in range(16))), 40)
            assert {answer.status for answer in together} == {200}
            assert len({answer.body for answer in together}) == 1
            answers.append(together[0].body)
        return answers

    double, well_known, other = await in_both(
        tmp_path, scenario, mount=mount, spawned='spawner="subprocess", request_timeout=20')
    assert (double, other) == (b"8", b"pong")
    seen = json.loads(well_known)
    assert (seen["path"], seen["raw_path"]) == ("/seen", "/.well-known/shop")


async def test_the_server_decides_who_serves_a_call_of_the_root(tmp_path):
    async def status(server, path, **options):
        query = "&".join(f"{k}={v}" for k, v in {"path": path, **options}.items())
        return (await ask(server, "/status_of", query=query.encode())).json

    async def scenario(server):
        found = {path: await status(server, path) for path in (
            "/double", "/nowhere", "/.hidden", "/local/ping", "/local/nowhere")}
        server.disable_application("local")
        found["disabled"] = await status(server, "/local/ping")
        found["timeout"] = await ask(
            server, "/status_of", query=b"path=/slow&timeout=0.2")
        found["timeout"] = found["timeout"].body
        await until(lambda: only_this_request(server))
        return found

    async def only_this_request(server):
        return (await ask(server, "/in_flight")).json == 1

    assert await in_both(tmp_path, scenario, mount="") == {
        "/double": 200, "/nowhere": 404, "/.hidden": 404, "/local/ping": 200,
        "/local/nowhere": 404, "disabled": 503, "timeout": b"timeout"}


async def test_a_post_of_the_root_to_itself_arrives_once(tmp_path):
    async with running(site(tmp_path, f"{SPAWNED}, max_calls=1", mount=""), wait=False) as server:
        await ready(server)
        assert (await ask(server, "/post_own", query=b"path=/count")).status == 200

        async def counted():
            return (await ask(server, "/count")).json == 1

        await until(counted)
        await asyncio.sleep(0.2)
        assert await counted()


async def test_an_attribute_that_looks_like_a_resolver_does_not_stop_the_server(tmp_path):
    custom = f'{SPAWNED}, custom={{"resolver": "test"}}'
    path = tmp_path / "config.py"
    write_site(path, RECIPE.replace("STARTUP_DELAY", "0").replace("DECLARATION", f'mount="store", {custom}')
               .replace("def __init__(self, **kwargs):\n        super().__init__(**kwargs)\n        self.route",
                        "def __init__(self, custom, **kwargs):\n        super().__init__(**kwargs)\n"
                        "        self.custom = custom\n        self.route")
               .replace("return self.greeting", "return self.custom"))
    async with asyncio.timeout(30), running(str(path), wait=False) as server:
        await ready(server)
        assert (await ask(server, "/store/greeted")).json == {"resolver": "test"}
        assert (await ask(server, "/local/ping")).body == b"pong"


async def test_the_services_of_the_server(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def scenario(server):
        # Two requests: the storage answers in the same way in each of them.
        stored = [(await ask(server, "/store/stored", query=query)).body for query in (b"text=x", b"")]
        return (await ask(server, "/store/services")).json, stored

    services, stored = await in_both(tmp_path, scenario)
    assert services == {
        "own": {"name": "shop:default", "opened": True, "dsn": "own-dsn"},
        "shared": {"name": "main", "opened": True, "dsn": "main-dsn"},
        "url": "https://shop.example.com", "debug": "sql", "loop": "loop",
        "site": "shopsite", "enabled": True}
    assert stored == [b"x", b"x"]


async def test_on_startup_calls_another_application(tmp_path):
    async def scenario(server):
        return (await ask(server, "/store/greeted")).body

    assert await in_both(tmp_path, scenario) == b"pong"


async def test_a_message_reaches_the_page_of_the_browser(tmp_path):
    async def scenario(server):
        browser = Socket(server, "/store/_wsx")
        await browser.open()
        await browser.say(WsxEnvelope(id="1", method="POST", path="/store/_wsx/openchannel",
                                      page_id="p1").encode())
        assert WsxEnvelope((await browser.next())["text"]).status == 200
        sent = [(await ask(server, "/store/notify", query=b"page=" + page)).body
                for page in (b"p1", b"unknown")]
        message = (await browser.next())["text"]
        await browser.incoming.put({"type": "websocket.disconnect", "code": 1000})
        await browser.task
        return sent, message

    sent, message = await in_both(tmp_path, scenario)
    assert sent == [b"True", b"False"]
    envelope = WsxEnvelope(message)
    assert (envelope.path, envelope.page_id, envelope.data) == (
        "changed", "p1", {"n": 1, "text": "café"})


async def test_a_broadcast_reaches_every_application(tmp_path):
    async def scenario(server):
        return [(await ask(server, path, query=query)).json for path, query in (
            ("/store/ask_all", b""), ("/store/ask_all", b"reverse=1"),
            ("/store/ask_all_failing", b""))]

    forward, reverse, failing = await in_both(tmp_path, scenario)
    assert forward == [["shop", ["w", "shop"]], ["local", ["w", "local"]]]
    assert reverse == forward[::-1]
    assert failing == {"failed": ["shop"], "answered": ["local"]}


async def test_the_process_does_not_run_the_hooks_of_the_server(tmp_path):
    async with running(site(tmp_path), wait=False) as server:
        await ready(server)
        assert (await ask(server, "/store/stop_all")).status == 500


async def test_the_other_applications_are_not_in_the_process(tmp_path):
    async with running(site(tmp_path), wait=False) as server:
        await ready(server)
        assert b"kbus_call" in (await ask(server, "/store/others")).body


async def test_the_process_is_not_a_server(tmp_path):
    async with running(site(tmp_path), wait=False) as server:
        await ready(server)
        state = (await ask(server, "/store/state")).json
        assert "-P -m kajenn.remote" in command_line(state["pid"])
    loaded = set(state["modules"])
    assert not loaded & {"uvicorn", "genro_storage", "kajenn.server", "kajenn.asgi_server",
                         "kajenn.server_app", "config"}


async def test_the_process_receives_only_the_variables_of_its_application(tmp_path):
    async with running(site(tmp_path), wait=False) as server:
        await ready(server)
        state = (await ask(server, "/store/state")).json
    assert state["title"] == "from-env"
    received = set(state["environment"])
    assert "SHOP_TITLE" in received
    assert not received & {"RESERVED_KEY", "RESERVED_ORIGINS", "SERVER_ONLY", "PYTHONPATH",
                           "KAJENN_KBUS_PARENT", "KAJENN_KBUS_OPTIONS"}


async def test_the_recipe_declares_the_variables_of_the_libraries(tmp_path, monkeypatch):
    # PYTHONPATH is such a variable: the module on it is found only when it is declared.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "only_on_pythonpath.py").write_text("")
    monkeypatch.setenv("PYTHONPATH", str(elsewhere))
    declared = f'{SPAWNED}, environment_names=["PYTHONPATH", "SERVER_ONLY"]'
    for name, declaration, status in (("no", SPAWNED, 500), ("yes", declared, 200)):
        async with running(site(tmp_path / name, declaration), wait=False) as server:
            await ready(server)
            answer = await ask(server, "/store/imported", query=b"name=only_on_pythonpath")
            assert answer.status == status
            received = (await ask(server, "/store/state")).json["environment"]
            assert ("SERVER_ONLY" in received) == (status == 200)


async def test_the_module_of_the_application_is_in_the_working_directory(tmp_path, monkeypatch):
    path = site(tmp_path / "site")
    work = tmp_path / "work"
    work.mkdir()
    module = next((tmp_path / "site").glob("site_*.py"))
    module.rename(work / module.name)
    monkeypatch.chdir(work)
    monkeypatch.syspath_prepend(str(work))
    async with running(path, wait=False) as server:
        await ready(server)


async def test_a_class_of_the_recipe_leaves_only_its_application_down(tmp_path, caplog):
    path = tmp_path / "config.py"
    path.write_text(RECIPE.replace("DECLARATION", SPAWNED).replace("STARTUP_DELAY", "0"))
    async with running(str(path), wait=False) as server:
        await until(lambda: answers(server, "/local/ping"))
        assert (await ask(server, "/shop/state")).status == 503
    assert "'shop' stays disabled" in caplog.text and "(module 'config')" in caplog.text


async def test_a_new_process_receives_the_live_configuration(tmp_path, monkeypatch):
    async with running(site(tmp_path), wait=False) as server:
        await ready(server)
        monkeypatch.setenv("NEW_TITLE", "changed")
        server.config.node("applications.shop.parameters").attr["title"] = EnvResolver("NEW_TITLE")
        first = server.kbus_pids["shop"]
        os.kill(first, signal.SIGKILL)
        await until(lambda: server.kbus_pids.get("shop") not in (None, first))
        state = (await ask(server, "/store/state")).json
        assert state["title"] == "changed"
        assert "SHOP_TITLE" not in state["environment"]


async def test_an_application_added_to_the_running_server_is_not_in_the_recipe(tmp_path):
    async with running(site(tmp_path), wait=False) as server:
        await ready(server)
        module = type(server.applications["local"]).__module__
        await server.kbus_call("/_server/applications/add", {
            "app_class": f"{module}:Local", "code": "added",
            "params": {"spawner": "subprocess"}}, auth=ADMIN)
        await until(lambda: answers(server, "/added/ping"))
        assert server.kbus_pids["added"] != os.getpid()


async def test_an_application_declared_without_a_recipe(tmp_path, monkeypatch):
    # AsgiServer(applications=[...]) writes the same configuration as a recipe. There is
    # no folder of config.py: the process imports from the working directory.
    monkeypatch.chdir(tmp_path)
    write_site(tmp_path / "config.py", RECIPE.replace("DECLARATION", SPAWNED)
               .replace("STARTUP_DELAY", "0"))
    module = import_module(next(tmp_path.glob("site_*.py")).stem)
    server = AsgiServer(applications=[
        (module.Local, {"code": "pinger", "spawner": "subprocess"})])
    await start_server(server)
    assert (await ask(server, "/pinger/ping")).body == b"pong"
    assert server.kbus_pids["pinger"] != os.getpid()


async def test_nothing_is_called_before_the_application_started(tmp_path):
    async with running(site(tmp_path, startup_delay=1), wait=False) as server:
        with pytest.raises(kbus.Error):
            await server.applications["shop"].remote_call("names_of", "w")
        assert (await ask(server, "/store/state")).status == 503
        await ready(server)
        assert await server.applications["shop"].remote_call("names_of", "w") == ["w", "shop"]


async def test_an_open_stream_does_not_hold_the_end_of_the_process(tmp_path):
    async with running(site(tmp_path), wait=False) as server:
        await ready(server)
        client = Client(server, "/store/forever")
        await until(lambda: b"tick" in client.body)
        spawner = server.kbus_spawners["subprocess"]
        process = spawner.processes["application:shop"]
        await spawner.stop("application:shop")
        assert process.returncode == 0  # it ended by itself: nobody killed it
        await client.done()
        assert not client.complete


async def test_the_events_of_mcp_open_in_the_process_and_end_with_it(tmp_path):
    async with running(site(tmp_path), wait=False) as server:
        await ready(server)
        client = Client(server, "/store/_meta/mcp", headers=[(b"accept", b"text/event-stream")])
        await until(lambda: client.status is not None)
        assert client.status == 200
        await server.kbus_spawners["subprocess"].stop("application:shop")
        await client.done()


async def test_another_protocol_is_refused_before_the_configuration(tmp_path, monkeypatch, caplog):
    monkeypatch.setitem(SPAWNERS, "by_hand", ByHand)
    async with running(site(tmp_path, 'spawner="by_hand"'), wait=False) as server:
        url = server.kbus_spawners["by_hand"].urls[0]
        member, address = member_of(url, None)
        await member.connect(address)
        with pytest.raises(kbus.Error) as refused:
            await member.call("server.configuration", kbus.Message(
                {"protocol": 0, "version": "0.0.9"}))
        assert "dsn" not in str(refused.value)
        await member.close()
    assert "0.0.9" in caplog.text and url.partition(":")[2].partition("@")[0] not in caplog.text


async def test_the_process_takes_no_configuration_it_did_not_ask_for(tmp_path):
    async with running(site(tmp_path), wait=False) as server:
        await ready(server)
        with pytest.raises(kbus.Error):
            await server.kbus_member.call("shop.configuration", kbus.Message({}, b'{"sections":[]}'))
        assert (await ask(server, "/store/state")).json["title"] == "from-env"


@pytest.mark.parametrize("trusted", [True, False])
async def test_the_process_asks_the_configuration_only_to_a_verified_server(tmp_path, trusted):
    authority, stranger = trustme.CA(), trustme.CA()
    certificate = authority.issue_cert("127.0.0.1")
    context = trustme_context(certificate)
    (authority if trusted else stranger).cert_pem.write_to_path(tmp_path / "ca.pem")
    with sockets.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        address = f"127.0.0.1:{probe.getsockname()[1]}/kbus"
    asked: list[str] = []

    async def server_side(message: kbus.Message, reply: Any) -> None:
        asked.append(message.meta["route"])
        raise kbus.Refused("this server gives nothing")

    dispatcher = kbus.Dispatcher({"server": "s" * 64, "shop": "t" * 64})
    await dispatcher.listen(f"wss://{address}", ssl=context)
    member = kbus.Member("server", secret="s" * 64, handler=server_side)
    try:
        await member.connect(dispatcher)
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-P", "-m", "kajenn.remote", stderr=asyncio.subprocess.PIPE,
            env={"PATH": os.environ["PATH"],
                 "KAJENN_KBUS_PARENT": f"wss://shop:{'t' * 64}@{address}",
                 "KAJENN_KBUS_OPTIONS": json.dumps(
                     {"limits": {}, "cafile": str(tmp_path / "ca.pem")})})
        _, errors = await asyncio.wait_for(process.communicate(), 20)
    finally:
        await member.close()
        await dispatcher.close()
    assert process.returncode != 0
    assert asked == (["configuration"] if trusted else [])
    assert b"t" * 64 not in errors


def trustme_context(certificate: trustme.LeafCert) -> Any:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    certificate.configure_cert(context)
    return context
