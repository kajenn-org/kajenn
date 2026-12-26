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

"""The approved applications of a workspace on a running server: publish, failure, restore."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from typing import Any

import pytest
from genro_routes import route

from kajenn import AsgiServer, RoutedApplication
from kajenn.workspaces import ApprovedRevision, MountFailed, RevisionStore, WorkspaceMounts
from tests.conftest import LifespanRunner, ask_app
from tests.core.test_external_application import request, running
from tests.core.test_external_application_websocket import Socket, write_socket_recipe


class Shop(RoutedApplication):
    """An application that starts, or not, and whose probe answers, or not."""

    def __init__(self, word: str = "", starts: bool = True, works: bool = True,
                 **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.word, self.starts, self.works = word, starts, works

    def on_startup(self) -> None:
        if not self.starts:
            raise ConnectionError("no service")

    @route()
    def hello(self) -> dict[str, Any]:
        return {"word": self.word, "pid": os.getpid()}

    @route()
    def check(self) -> dict[str, bool]:
        if not self.works:
            raise RuntimeError("broken revision")
        return {"ok": True}


def revision(name: str, application: str = "shop", **params: Any) -> ApprovedRevision:
    return ApprovedRevision(application, name, f"{__name__}:Shop", "check",
                            {"word": name, **params})


@asynccontextmanager
async def workspace(tmp_path, **options: Any):
    """One runtime of the workspace: a new server over the same storage."""
    server = AsgiServer(applications=[], storage=[
        {"name": "site", "protocol": "local", "base_path": str(tmp_path)}])
    runner = LifespanRunner(server)
    await runner.startup()
    try:
        store = RevisionStore(server.storage.node("site:workspace.json"))
        yield WorkspaceMounts(server, store, **options)
    finally:
        await runner.shutdown()


async def word(mounts: WorkspaceMounts, application: str) -> Any:
    """What the served revision of ``application`` answers."""
    answer = await ask_app(mounts.server, f"/{mounts.route_list[application]}/hello")
    return json.loads(answer["body"])["word"]


async def status(mounts: WorkspaceMounts, code: str) -> int:
    return (await ask_app(mounts.server, f"/{code}/hello"))["status"]


async def test_four_applications_share_one_runtime(tmp_path):
    async with workspace(tmp_path) as mounts:
        await mounts.restore()
        names = ("one", "two", "three", "four")
        await asyncio.gather(*(mounts.publish(revision("r1", name)) for name in names))
        assert mounts.route_list == {name: f"{name}_r1" for name in names}
        pids = set()
        for code in mounts.route_list.values():
            pids.add(json.loads((await ask_app(mounts.server, f"/{code}/hello"))["body"])["pid"])
        assert pids == {os.getpid()}
        assert mounts.mounts_ready


async def test_a_new_revision_takes_the_place_of_the_old_one(tmp_path):
    async with workspace(tmp_path) as mounts:
        await mounts.restore()
        await mounts.publish(revision("r1"))
        await mounts.publish(revision("r2"))
        assert await word(mounts, "shop") == "r2"
        assert await status(mounts, "shop_r1") == 404


@pytest.mark.parametrize("fault", [{"starts": False}, {"works": False}, {"unknown": 1}])
async def test_a_failed_revision_leaves_the_working_one(tmp_path, fault):
    async with workspace(tmp_path, mount_timeout=0.3) as mounts:
        await mounts.restore()
        await mounts.publish(revision("r1"))
        with pytest.raises(MountFailed):
            await mounts.publish(revision("r2", **fault))
        assert await word(mounts, "shop") == "r1"
        assert await status(mounts, "shop_r2") == 404
        assert mounts.mounts_ready
    async with workspace(tmp_path) as replaced:
        assert await replaced.restore() == {}
        assert await word(replaced, "shop") == "r1"


async def test_a_first_revision_that_fails_opens_no_route(tmp_path):
    async with workspace(tmp_path) as mounts:
        await mounts.restore()
        with pytest.raises(MountFailed):
            await mounts.publish(revision("r1", works=False))
        assert mounts.route_list == {}
        assert not (tmp_path / "workspace.json").exists()


async def test_a_store_that_cannot_be_written_changes_nothing(tmp_path, monkeypatch):
    async with workspace(tmp_path) as mounts:
        await mounts.restore()
        await mounts.publish(revision("r1"))

        def full(revisions):
            raise OSError("no space left")

        monkeypatch.setattr(mounts.store, "save_revisions", full)
        with pytest.raises(OSError):
            await mounts.publish(revision("r2"))
        with pytest.raises(OSError):
            await mounts.withdraw("shop")
        assert await word(mounts, "shop") == "r1"
        assert await status(mounts, "shop_r2") == 404


async def test_a_replaced_runtime_serves_the_approved_revisions_only(tmp_path):
    async with workspace(tmp_path) as mounts:
        await mounts.restore()
        for one in (revision("r1"), revision("r2"), revision("r1", "blog"), revision("r1", "old")):
            await mounts.publish(one)
        await mounts.withdraw("old")
        await mounts.change_application("add", "shop_draft", app_class=f"{__name__}:Shop")
    async with workspace(tmp_path) as replaced:
        assert not replaced.mounts_ready
        assert await replaced.restore() == {}
        assert replaced.route_list == {"shop": "shop_r2", "blog": "blog_r1"}
        assert replaced.mounts_ready
        for code in ("shop_r1", "old_r1", "shop_draft"):
            assert await status(replaced, code) == 404


async def test_restore_serves_the_others_and_tries_a_failed_one_again(tmp_path):
    flag = tmp_path / "service_up"
    late = ApprovedRevision("late", "r1", f"{__name__}:NeedsService", "check",
                            {"flag": str(flag)})
    flag.touch()
    async with workspace(tmp_path) as mounts:
        await mounts.restore()
        await mounts.publish(late)
        await mounts.publish(revision("r1"))
    flag.unlink()
    async with workspace(tmp_path) as replaced:
        assert list(await replaced.restore()) == ["late"]
        assert replaced.route_list == {"shop": "shop_r1"}
        assert not replaced.mounts_ready
        flag.touch()
        assert await replaced.restore() == {}
        assert replaced.mounts_ready


class NeedsService(RoutedApplication):
    """An application whose probe answers only while the file ``flag`` exists."""

    def __init__(self, flag: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.flag = flag

    @route()
    def check(self) -> dict[str, bool]:
        if not os.path.exists(self.flag):
            raise RuntimeError("service down")
        return {"ok": True}


async def test_withdraw_closes_the_route_and_leaves_the_others(tmp_path):
    async with workspace(tmp_path) as mounts:
        await mounts.restore()
        await mounts.publish(revision("r1"))
        await mounts.publish(revision("r1", "blog"))
        await mounts.withdraw("shop")
        assert mounts.route_list == {"blog": "blog_r1"}
        assert await status(mounts, "shop_r1") == 404
        assert await word(mounts, "blog") == "r1"
        with pytest.raises(LookupError):
            await mounts.withdraw("shop")


async def test_a_revision_name_is_immutable(tmp_path):
    async with workspace(tmp_path) as mounts:
        with pytest.raises(RuntimeError):
            await mounts.publish(revision("r1"))
        await mounts.restore()
        await mounts.publish(revision("r1"))
        app = mounts.server.applications["shop_r1"]
        await mounts.publish(revision("r1"))
        assert mounts.server.applications["shop_r1"] is app
        with pytest.raises(ValueError):
            await mounts.publish(revision("r1", works=False))
    with pytest.raises(ValueError):
        revision("r_1")


async def test_a_code_claimed_by_another_application_stays_with_it(tmp_path):
    async with workspace(tmp_path) as mounts:
        await mounts.restore()
        await mounts.change_application("add", "shop_r1", app_class=f"{__name__}:Shop",
                                        params={"word": "declared"})
        with pytest.raises(MountFailed):
            await mounts.publish(revision("r1"))
        assert "shop_r1" in mounts.server.applications


async def test_the_other_processes_and_connections_are_not_touched(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    async with running(write_socket_recipe(tmp_path)) as server:
        mounts = WorkspaceMounts(server, RevisionStore(server.storage.node("site:approved.json")))
        _, before = await request(server, "/billing/prepared_state")
        socket = Socket(server, "/billing/socket")
        await socket.open()

        async def echoes(text: str) -> None:
            await socket.say(text)
            assert (await socket.next())["text"] == text

        await mounts.restore()
        await mounts.publish(revision("r1"))
        await echoes("first")
        await mounts.publish(revision("r2"))
        await echoes("second")
        with pytest.raises(MountFailed):
            await mounts.publish(revision("r3", works=False))
        await echoes("third")
        await mounts.withdraw("shop")
        await echoes("fourth")
        _, after = await request(server, "/billing/prepared_state")
        await socket.incoming.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(socket.task, 10)
    assert after["pid"] == before["pid"] != os.getpid()
