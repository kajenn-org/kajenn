# Copyright 2026 Softwell S.r.l.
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

"""A server that admits a process it did not start: ``spawner="prepared"`` (kajenn#198).

Each test runs a real server and the real ``python -m kajenn.remote --wait``.
The test takes the place of the platform: it starts, stops and kills the
processes, and it writes the file of the credential.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import kbus
import pytest
from kbus.message import make_message

from kajenn import AsgiServer, Avatar, kbus_mixin
from kajenn.config.transport import dump_configuration
from kajenn.worker_credential import WorkerCredential

from tests.conftest import measured
from .test_external_application import running
from .test_remote_process_border import ADMIN, Client, answers, ask, until

METRICS = Avatar("scraper", ["SERVER_METRICS"])

SHOP = '''
import asyncio
import os
import time

from genro_routes import route

from kajenn import RoutedApplication

FOLDER = os.path.dirname(__file__)


def flag(name):
    return os.path.exists(os.path.join(FOLDER, name))


class Shop(RoutedApplication):
    async def on_startup(self):
        with open(os.path.join(FOLDER, "building"), "a") as log:
            log.write(f"{os.getpid()}\\n")
        while flag("slow"):
            await asyncio.sleep(0.05)
        if flag("database_down"):
            raise ConnectionError("the database is down")

    def on_remove(self):
        with open(os.path.join(FOLDER, "removed"), "a") as log:
            log.write("on_remove\\n")

    @route()
    def pid(self):
        return os.getpid()

    @route()
    def login_ui(self):
        settings = self.server.login_settings
        if settings is not None:
            settings["dialogUrl"] = "changed"
        return {"settings": self.server.login_settings}

    @route()
    async def endless(self):
        await asyncio.Event().wait()
'''

RECIPE = '''
import prepared_shop
from genro_bag.resolvers import EnvResolver, FileResolver
from genro_routes import route

from kajenn import RoutedApplication
from kajenn.config.templates import CONFIGURATION_TEMPLATES


class Pages(RoutedApplication):
    @route()
    def ping(self):
        return "pong"


class Recipe(CONFIGURATION_TEMPLATES["default"]):
    def server_section(self, cfg):
        cfg.server(shutdown_timeout_seconds=3).kbus(address="unix://SOCKETS/kbus.sock")

    def applications_section(self, cfg):
        apps = cfg.applications()
        apps.application(code="pages", app_class=Pages)
        apps.application(code="hosted", app_class=prepared_shop.Shop, spawner="subprocess")
        apps.application(code="shop", app_class="prepared_shop:Shop", mount="shop", OPTIONS)
'''

PREPARED = 'spawner="prepared", worker_credential=FileResolver("FOLDER/credential")'


class Platform:
    """Who starts the processes of ``shop`` and holds its credential."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.sockets = tempfile.mkdtemp(prefix="kp")
        self.credential = folder / "credential"
        self.credential.write_text("first\n")
        self.output = folder / "output"
        self.processes: list[asyncio.subprocess.Process] = []
        (folder / "prepared_shop.py").write_text(SHOP)

    def config(self, options: str = PREPARED) -> str:
        path = self.folder / "config.py"
        path.write_text(RECIPE.replace("OPTIONS", options).replace("FOLDER", str(self.folder))
                        .replace("SOCKETS", self.sockets))
        return str(path)

    async def start(self, credential: str | None = None,
                    file: Path | None = None) -> asyncio.subprocess.Process:
        """A process that enters with ``credential``, or with the one in ``file``.

        Without the two, it reads the file that the server reads.
        """
        entry = {"KAJENN_KBUS_PARENT": f"unix://shop@{self.sockets}/kbus.sock",
                 "KAJENN_WORKER_CREDENTIAL_FILE": str(file or self.credential)}
        if credential is not None:
            entry = {"KAJENN_KBUS_PARENT": f"unix://shop:{credential}@{self.sockets}/kbus.sock"}
        with self.output.open("ab") as output:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-P", "-m", "kajenn.remote", "--wait", "--path", str(self.folder),
                stdout=output, stderr=output,
                env=measured({"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], **entry}))
        self.processes.append(process)
        return process

    def flag(self, name: str) -> Path:
        path = self.folder / name
        path.touch()
        return path

    async def builds(self, process: asyncio.subprocess.Process) -> None:
        """Wait until ``process`` runs ``on_startup``."""
        log = self.folder / "building"
        await until(lambda: log.exists() and str(process.pid) in log.read_text().split())

    async def close(self) -> None:
        for process in self.processes:
            if process.returncode is None:
                process.kill()
                await process.wait()
        shutil.rmtree(self.sockets, ignore_errors=True)


@pytest.fixture
async def platform(tmp_path, monkeypatch):
    monkeypatch.setattr(WorkerCredential, "CHECK_INTERVAL", 0.1)
    monkeypatch.setattr(WorkerCredential, "MISSING_LIMIT", 1.5)
    monkeypatch.setattr(kbus_mixin, "FORGET_CREDENTIALS_TIMEOUT", 1.0)
    monkeypatch.syspath_prepend(tmp_path)
    platform = Platform(tmp_path)
    yield platform
    await platform.close()
    sys.modules.pop("prepared_shop", None)


async def pid(server: AsgiServer, path: str = "/shop/pid") -> int | None:
    """The pid the application answers with, ``None`` when the mount answers 503."""
    answer = await ask(server, path)
    assert answer.status in (200, 503)
    return int(answer.body) if answer.status == 200 else None


async def serves(server: AsgiServer, process: asyncio.subprocess.Process) -> None:
    async def by_process() -> bool:
        return await pid(server) == process.pid
    await until(by_process)


async def ended(process: asyncio.subprocess.Process, seconds: float = 15) -> int:
    return await asyncio.wait_for(process.wait(), seconds)


async def command(server: AsgiServer, name: str, code: str = "shop") -> Any:
    return await server.kbus_call(f"/_server/applications/{name}", {"code": code}, auth=ADMIN)


async def losses(server: AsgiServer) -> dict[str, float]:
    """The losses of ``shop`` by cause, read from ``/_server/metrics``."""
    text = await server.kbus_call("/_server/metrics", {}, auth=METRICS)
    found = {}
    for line in str(text).splitlines():
        if line.startswith("kajenn_prepared_process_losses_total{"):
            found[line.partition('cause="')[2].partition('"')[0]] = float(line.split()[-1])
    return found


async def test_three_ways_to_run_an_application_on_one_server(platform):
    async with running(platform.config(), wait=False) as server:
        assert await pid(server) is None
        process = await platform.start()
        await serves(server, process)
        await until(lambda: server.is_enabled("hosted"))
        hosted = await pid(server, "/hosted/pid")
        assert hosted not in (None, process.pid, os.getpid())
        assert server.can_restart_external("hosted")
        assert not server.can_restart_external("shop")
        with pytest.raises(ValueError):
            server.restart_external("shop")
        assert await pid(server) == process.pid
        assert await pid(server, "/hosted/pid") == hosted
        process.kill()
        await ended(process)
        await until(lambda: "shop" not in server.kbus_pids)
        assert await pid(server) is None
        await until(lambda: answers(server, "/pages/ping"))
        assert await pid(server, "/hosted/pid") == hosted
        assert await losses(server) == {"lost": 1.0}


async def test_a_second_process_waits_and_replaces_the_first(platform):
    async with running(platform.config(), wait=False) as server:
        first = await platform.start()
        await serves(server, first)
        second = await platform.start()
        await until(lambda: "waits for its server" in platform.output.read_text())
        assert await pid(server) == first.pid
        first.terminate()
        assert await ended(first) == 0
        await serves(server, second)
        second.kill()
        await serves(server, await platform.start())


async def test_a_process_that_loses_the_server_while_it_starts_enters_again(platform):
    async with running(platform.config(), wait=False) as server:
        slow = platform.flag("slow")
        process = await platform.start()
        await platform.builds(process)
        server.kbus_dispatcher.disconnect("shop", server.kbus_dispatcher.connection_id("shop"))
        await until(lambda: server.kbus_dispatcher.connection_id("shop") is None)
        slow.unlink()
        await serves(server, process)
        assert await losses(server) == {}


async def test_a_first_start_interrupted_by_sigterm_does_not_open_the_mount(platform):
    async with running(platform.config(), wait=False) as server:
        slow = platform.flag("slow")
        process = await platform.start()
        await platform.builds(process)
        process.terminate()
        slow.unlink()
        assert await ended(process) == 0
        assert server.application_state("shop") == ("disabled", "mounting")
        assert await pid(server) is None
        await serves(server, await platform.start())


@pytest.mark.parametrize("first", ["worker", "server"])
async def test_a_credential_changed_during_the_startup_does_not_build_again(platform, first):
    own = platform.folder / "own"
    own.write_text("first\n")
    async with running(platform.config(), wait=False) as server:
        dispatcher = server.kbus_dispatcher
        slow = platform.flag("slow")
        process = await platform.start(file=own)
        await platform.builds(process)
        before = dispatcher.connection_id("shop")
        assert before is not None and await pid(server) is None
        if first == "worker":
            own.write_text("second\n")
            await asyncio.sleep(0.5)  # the server reads its own copy in the meantime
            assert dispatcher.connection_id("shop") == before
        platform.credential.write_text("second\n")
        await until(lambda: dispatcher.connection_id("shop") is None)
        with pytest.raises(kbus.Rejected, match="secret"):
            await kbus.Member("shop", secret="first", handler=None).connect(
                f"unix://{platform.sockets}/kbus.sock")
        assert await pid(server) is None
        own.write_text("second\n")
        slow.unlink()
        await serves(server, process)
        assert dispatcher.connection_id("shop") not in (None, before)
        assert (platform.folder / "building").read_text().split().count(str(process.pid)) == 1
        await server._member_lost("shop", None, before)
        assert await pid(server) == process.pid


async def test_the_process_enters_again_after_the_server_restarts(platform):
    async with running(platform.config(), wait=False) as server:
        first = await platform.start()
        await serves(server, first)
    await ended(first)
    second = await platform.start()
    async with running(platform.config(), wait=False) as server:
        await serves(server, second)


@pytest.mark.parametrize("moment", ["serving", "building"])
async def test_a_new_credential_expels_who_entered_with_the_old_one(platform, moment):
    async with running(platform.config(), wait=False) as server:
        slow = platform.flag("slow") if moment == "building" else None
        old = await platform.start("first")
        await (serves(server, old) if slow is None else platform.builds(old))
        platform.credential.write_text("second\n")
        refused, new = await platform.start("first"), await platform.start()
        await platform.builds(new)
        if slow is not None:
            slow.unlink()
        await serves(server, new)
        # One that was building tries to enter again for 30 seconds, then ends.
        await ended(old, 15 if slow is None else 45)
        assert await pid(server) == new.pid
        assert refused.returncode is None
        assert await losses(server) == ({"credential_changed": 1.0} if slow is None else {})


async def test_a_new_credential_ends_the_requests_in_progress(platform):
    async with running(platform.config(), wait=False) as server:
        process = await platform.start("first")
        await serves(server, process)
        waiting = Client(server, "/shop/endless")
        await until(lambda: server.requests.in_flight > 0)
        await asyncio.sleep(0.3)
        process.send_signal(signal.SIGSTOP)
        began = time.monotonic()
        platform.credential.write_text("second\n")
        assert (await waiting.done()).status == 503
        assert time.monotonic() - began < 5


async def test_a_short_absence_of_the_credential_changes_nothing(platform):
    async with running(platform.config(), wait=False) as server:
        process = await platform.start()
        await serves(server, process)
        platform.credential.unlink()
        await asyncio.sleep(0.6)
        platform.credential.write_text("first\n")
        await asyncio.sleep(1.5)
        # Two short absences do not add up.
        platform.credential.write_text("\n")
        await asyncio.sleep(0.6)
        platform.credential.write_text("first\n")
        await asyncio.sleep(0.3)
        assert await pid(server) == process.pid
        assert await losses(server) == {}


async def test_a_long_absence_suspends_the_entries_until_the_credential_is_back(platform):
    async with running(platform.config(), wait=False) as server:
        process = await platform.start("first")
        await serves(server, process)
        platform.credential.unlink()
        await ended(process)
        refused = await platform.start("first")
        await asyncio.sleep(1)
        assert await pid(server) is None
        platform.credential.write_text("first\n")
        await serves(server, refused)
        assert await losses(server) == {"credential_missing": 1.0}


async def test_a_server_without_the_credential_starts_and_admits_when_it_comes(platform):
    platform.credential.unlink()
    async with running(platform.config(), wait=False) as server:
        await until(lambda: answers(server, "/pages/ping"))
        process = await platform.start("first")
        await asyncio.sleep(1)
        assert await pid(server) is None
        platform.credential.write_text("first")
        await serves(server, process)


async def test_a_process_that_does_not_confirm_a_revocation_is_replaced(platform):
    async with running(platform.config(), wait=False) as server:
        frozen = await platform.start()
        await serves(server, frozen)
        frozen.send_signal(signal.SIGSTOP)
        await server.forget_credentials_everywhere()
        replacement = await platform.start()
        await serves(server, replacement)
        frozen.send_signal(signal.SIGCONT)
        await ended(frozen)
        await asyncio.sleep(0.5)
        assert await pid(server) == replacement.pid
        assert await losses(server) == {"unresponsive": 1.0}


async def test_a_late_notice_of_an_old_connection_does_not_touch_the_new_one(platform):
    async with running(platform.config(), wait=False) as server:
        process = await platform.start()
        await serves(server, process)
        for route in ("joined", "application_failed"):
            with pytest.raises(kbus.Refused):
                await server.serve_kbus_call(make_message({
                    "route": route, "from": "shop", "connection_id": "old", "pid": 1,
                    "started": False}, b""), None)
        assert await pid(server) == process.pid
        assert server.is_enabled("shop")


@pytest.mark.parametrize("moment", ["serving", "building"])
async def test_a_removed_application_disconnects_its_process_until_a_restart(platform, moment):
    async with running(platform.config(), wait=False) as server:
        slow = platform.flag("slow") if moment == "building" else None
        process = await platform.start()
        await (serves(server, process) if slow is None else platform.builds(process))
        assert await command(server, "remove") == {
            "code": "shop", "state": "removed", "until": "server_restart"}
        if slow is None:
            assert (platform.folder / "removed").read_text() == "on_remove\n"
        else:
            slow.unlink()
        await ended(process)
        again = await platform.start()
        await asyncio.sleep(1)
        assert (await ask(server, "/shop/pid")).status == 404
        assert again.returncode is None
    async with running(platform.config(), wait=False) as server:
        await serves(server, again)


async def test_a_disabled_application_stays_so_until_the_administrator_enables_it(platform):
    async with running(platform.config(), wait=False) as server:
        await command(server, "disable")
        first = await platform.start("first")
        await until(lambda: "shop" in server.kbus_pids)
        await asyncio.sleep(0.3)
        assert server.application_state("shop") == ("disabled", "switched_off")
        platform.credential.unlink()
        await ended(first)
        platform.credential.write_text("first\n")
        second = await platform.start()
        await until(lambda: "shop" in server.kbus_pids)
        await asyncio.sleep(0.3)
        assert await pid(server) is None
        assert (await command(server, "enable"))["state"] == "enabled"
        assert await pid(server) == second.pid


async def test_the_application_comes_back_when_its_database_does(platform):
    async with running(platform.config(), wait=False) as server:
        await serves(server, await platform.start())
        down = platform.flag("database_down")
        platform.processes[0].kill()
        failing = await platform.start()
        assert await ended(failing) == 1
        assert await pid(server) is None
        assert server.application_state("shop") == ("disabled", "mounting")
        down.unlink()
        await serves(server, await platform.start())


async def test_a_disable_during_a_failed_start_survives_the_next_good_one(platform):
    down = platform.flag("database_down")
    async with running(platform.config(), wait=False) as server:
        assert await ended(await platform.start()) == 1
        await command(server, "disable")
        down.unlink()
        process = await platform.start()
        await until(lambda: "shop" in server.kbus_pids)
        await asyncio.sleep(0.3)
        assert await pid(server) is None
        await command(server, "enable")
        assert await pid(server) == process.pid


@pytest.mark.parametrize(("options", "words"), [
    ('spawner="prepared"', "needs a worker_credential"),
    ('spawner="subprocess", worker_credential="s3cret"', "goes only with"),
    ('worker_credential="s3cret"', "goes only with"),
    ('spawner="prepared", worker_credential="s3cret", hook=lambda: 1', "cannot be imported"),
], ids=["no_credential", "another_spawner", "no_spawner", "cannot_travel"])
async def test_a_wrong_declaration_disables_that_application_alone(
        platform, caplog, options, words):
    async with running(platform.config(options), wait=False) as server:
        await until(lambda: server.is_enabled("hosted"))
        await until(lambda: answers(server, "/pages/ping"))
        assert await pid(server, "/hosted/pid") is not None
        await platform.start("s3cret")
        await asyncio.sleep(1)
        assert await pid(server) is None
        assert "'shop'" in caplog.text
        assert words in caplog.text
        assert "s3cret" not in caplog.text


async def test_a_prepared_application_can_be_added_to_a_running_server(platform):
    async with running(platform.config(), wait=False) as server:
        await command(server, "remove")
        await server.kbus_call("/_server/applications/add", {
            "app_class": "prepared_shop:Shop", "code": "shop",
            "params": {"spawner": "prepared", "worker_credential": "third"}}, auth=ADMIN)
        await serves(server, await platform.start("third"))
        await command(server, "remove")
        await server.kbus_call("/_server/applications/add", {
            "app_class": "prepared_shop:Shop", "code": "shop",
            "params": {"spawner": "prepared"}}, auth=ADMIN)
        await until(lambda: "shop" not in server.applications)


@pytest.mark.parametrize("written", [
    'FileResolver("FOLDER/credential")', 'EnvResolver("SHOP_ENTRY_WORD")', '"first-s3cret"'],
    ids=["file", "environment", "text"])
async def test_the_credential_never_leaves_the_server(platform, monkeypatch, caplog, written):
    caplog.set_level("DEBUG")
    platform.credential.write_text("first-s3cret\n")
    monkeypatch.setenv("SHOP_ENTRY_WORD", "first-s3cret")
    config = platform.config(f'spawner="prepared", worker_credential={written}')
    async with running(config, wait=False) as server:
        await serves(server, await platform.start("first-s3cret"))
        said = [dump_configuration(server.config, "shop").decode()]
        for path, avatar in (("/", ADMIN), ("/applications/list", ADMIN), ("/metrics", METRICS)):
            said.append(str(await server.kbus_call(f"/_server{path}", {}, auth=avatar)))
        platform.credential.unlink()
        monkeypatch.delenv("SHOP_ENTRY_WORD")
        if "Resolver" in written:
            await until(lambda: "shop" not in server.kbus_pids)
        said.append(str(await command(server, "remove")))
    everything = "\n".join([*said, caplog.text, platform.output.read_text()])
    for word in ("s3cret", "SHOP_ENTRY_WORD", str(platform.credential)):
        assert word not in everything
    assert "worker_credential" not in said[0]


@pytest.mark.parametrize("auth", [None, "AuthApplicationBase", "WithDialog"])
async def test_login_settings_on_primary_subprocess_and_prepared(platform, auth):
    path = Path(platform.config())
    if auth:
        path.write_text("""
from kajenn import AuthApplicationBase
from tests.storage_support import MemoryAuthStore


class WithDialog(AuthApplicationBase):
    login_dialog_url = "/identity/sign-in"

""" + path.read_text() + f"""
        apps.application(code="_auth", app_class={auth}, mount="identity").store(
            store_class=MemoryAuthStore)
""")
    expected = ({"dialogUrl": "/identity/sign-in", "logoutUrl": "/identity/logout"}
                if auth == "WithDialog" else None)
    async with running(str(path), wait=False) as server:
        await serves(server, await platform.start())
        await until(lambda: server.is_enabled("hosted"))
        settings = server.login_settings
        assert settings == expected
        if settings is not None:
            settings.clear()
            assert server.login_settings == expected
        for code in ("shop", "hosted"):
            answer = await ask(server, f"/{code}/login_ui")
            assert answer.status == 200
            assert answer.json == {"settings": expected}


async def test_local_refusal_follows_worker_lifecycle(platform):
    from kajenn.config.transport import load_configuration
    from kajenn.lifespan import STOPPING
    from kajenn.remote.parent import RemoteParent

    async with running(platform.config(), wait=False) as server:
        config = load_configuration(dump_configuration(server.config, "shop"))
        worker = RemoteParent(config, "shop", None)
        app = worker.application
        assert worker.refusal(app).status_code == 503
        worker._ready = True
        assert worker.refusal(app) is None
        assert worker.refusal(server.applications["shop"]).status_code == 503
        worker.lifespan.failed_startups.add("shop")
        assert worker.refusal(app).status_code == 503
        worker.lifespan.failed_startups.clear()
        worker.state = STOPPING
        assert worker.refusal(app).status_code == 503
        retiring = RemoteParent(config, "shop", None)
        retiring._ready = True
        await retiring._remove()
        assert retiring.refusal(retiring.application).status_code == 503
