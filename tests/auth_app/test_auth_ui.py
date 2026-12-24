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

"""Contract tests of the Gramlot pages of ``/_auth/ui`` and of the login dialog of a protected page.

A real ``AsgiServer`` serves ``GramlotAuthApplication`` and an ordinary Gramlot
application. Each test is one browser: an ``httpx`` client with its cookie jar.
It opens a page, reads the bootstrap, and calls the page with the Gramlot RPC
envelope, as the browser runtime does. The tests read what a caller sees.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from genro_storage import StorageManager

pytest.importorskip("gramlot_py_server")

from genro_tytx import to_tytx  # noqa: E402
from gramlot.documents import read_answer  # noqa: E402
from gramlot_py_server.kajenn import Application as GramlotApplication  # noqa: E402

from tests.auth_app.test_auth_application import user  # noqa: E402
from tests.conftest import start_server  # noqa: E402

from kajenn import AsgiServer  # noqa: E402
from kajenn.config.templates import DefaultConfiguration  # noqa: E402
from kajenn.auth_app.ui import GramlotAuthApplication  # noqa: E402

HOST = "http://app.localhost"

PROTECTED_PAGE = '''
from gramlot import Page as BasePage, endpoint


class Page(BasePage):
    def pageAuthTags(self):
        return "WAREHOUSE"

    def main(self, root):
        root.h1(self.request_identity.identity)

    @endpoint
    def who(self, **kwargs):
        return {"identity": self.request_identity.identity,
                "group": self.request_identity.group,
                "tags": list(self.request_identity.tags)}

    @endpoint(auth="ADJUSTMENT")
    def reasons(self, **kwargs):
        return "Inventory count"
'''


PROVIDER = {"issuer": "https://accounts.example.com", "client_id": "client-123"}

#: The elements of the login page that only the password login uses.
PASSWORD_ELEMENTS = ("login-identity", "login-password", "login-group", "login-submit",
                     "login-forgot")


def build_server(tmp_path: Path, *, seeded: bool = True, key: str | None = None,
                 external_url: str | None = None, **auth_options: Any) -> AsgiServer:
    """``_auth`` with its Gramlot pages and the protected page at ``/stock``.

    ``tmp_path`` keeps the files: a second server on it reads the same records.
    """
    pages = tmp_path / "pages"
    pages.mkdir(exist_ok=True)
    (pages / "index.py").write_text(PROTECTED_PAGE)
    storage_key = key or Fernet.generate_key().decode()

    class Site(DefaultConfiguration):
        def storage_section(self, cfg: Any) -> None:
            storage = cfg.storage(app=StorageManager, storage_key=storage_key)
            for name in ("site", "home"):
                storage.local(name=name, base_path=str(tmp_path))

        def applications_section(self, cfg: Any) -> None:
            apps = cfg.applications()
            apps.application(code="_auth", app_class=GramlotAuthApplication, **auth_options)
            apps.application(code="stock", mount="stock", app_class=GramlotApplication,
                             pages=str(pages)).request(body="raw")

    server = AsgiServer(config=Site, external_url=external_url)
    if seeded:
        store = server.applications["_auth"].store
        store.save_group({"code": "admins", "tags": ["AUTH_ADMIN"]})
        store.save_group({"code": "stores", "tags": ["WAREHOUSE"]})
        store.save_group({"code": "office", "tags": ["ADJUSTMENT"]})
        store.save_user(user(store, "root", "rootpw", groups=["admins"], primary_group="admins"))
        store.save_user(user(store, "ada", "adapw", groups=["stores", "office"]))
        store.save_user(user(store, "solo", "solopw", groups=["stores"]))
        store.save_user(user(store, "plain", "plainpw", tags=["WAREHOUSE"]))
    return server


@pytest.fixture
async def server(tmp_path: Path) -> AsyncIterator[AsgiServer]:
    built = build_server(tmp_path)
    await start_server(built)
    yield built


def client_of(server: AsgiServer) -> httpx.AsyncClient:
    """One browser: a cookie jar on the ASGI server."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=server), base_url=HOST)


def read_reply(text: str) -> dict[str, Any]:
    """The envelope of an RPC answer; a Bag result, sent as a block after it, is its ``value``."""
    envelope, blocks = read_answer(text)
    if blocks:
        envelope["value"] = blocks[0]
    reply: dict[str, Any] = envelope
    return reply


class Page:
    """One open Gramlot page of a browser."""

    def __init__(self, client: httpx.AsyncClient, prefix: str, bootstrap: str) -> None:
        self.client = client
        self.prefix = prefix
        self.bootstrap = bootstrap
        self.page_id = re.search(r'"pageId":"([^"]+)"', bootstrap).group(1)  # type: ignore[union-attr]

    @classmethod
    async def open(cls, client: httpx.AsyncClient, prefix: str, path: str = "/") -> Page:
        answer = await client.get(f"{prefix}{path}")
        assert answer.status_code == 200, answer.text
        return cls(client, prefix, answer.text)

    async def envelope(self, name: str, params: dict[str, Any] | None = None,
                       content_type: str = "data", origin: str = HOST) -> httpx.Response:
        body = to_tytx({"id": uuid4().hex, "pageId": self.page_id, "contentType": content_type,
                        "name": name, "params": params or {}})
        return await self.client.post(f"{self.prefix}/gramlot/rpc", content=body,
                                       headers={"content-type": "application/json", "origin": origin})

    async def call(self, name: str, **params: Any) -> Any:
        """The value of a data call; fails on an error outcome."""
        reply = read_reply((await self.envelope(name, params)).text)
        assert "error" not in reply, reply["error"]
        return reply["value"]

    async def outcome(self, name: str, content_type: str = "data", **params: Any) -> str:
        """The error code of a call; fails on a value."""
        reply = read_reply((await self.envelope(name, params, content_type)).text)
        assert "error" in reply, reply
        code: str = reply["error"]["code"]
        return code

    async def main(self) -> Any:
        return read_reply((await self.envelope("main", content_type="source")).text)


async def sign_in(client: httpx.AsyncClient, identity: str, password: str, group: str = "") -> Any:
    """The two steps of the login page: credentials, then the group."""
    login = await Page.open(client, "/_auth/ui", "/login")
    checked = await login.call("check_credentials", identity=identity, password=password)
    assert checked["challenge"], checked
    return await login.call("confirm_group", challenge=checked["challenge"], group=group)


async def session_state(client: httpx.AsyncClient) -> Any:
    return (await client.get("/_auth/session_state")).json()


class TestProtectedPage:
    async def test_anonymous_page_gets_the_dialog_module(self, server: AsgiServer) -> None:
        async with client_of(server) as client:
            page = await Page.open(client, "/stock")
            assert '"serverAdapter":"/stock/gramlot/kajenn-login.js"' in page.bootstrap
            assert (await page.main())["error"]["code"] == "not_authenticated"
            module = await client.get("/stock/gramlot/kajenn-login.js")
            assert module.status_code == 200
            assert module.headers["content-type"].startswith("text/javascript")
            assert '"dialogUrl": "/_auth/ui/login"' in module.text
            assert '"logoutUrl": "/_auth/logout"' in module.text

    async def test_api_errors_stay_readable(self, server: AsgiServer) -> None:
        async with client_of(server) as client:
            page = await Page.open(client, "/stock")
            reply = await page.envelope("who")
            assert reply.headers["content-type"].startswith("application/json")
            assert read_reply(reply.text)["error"]["code"] == "not_authenticated"
            assert "<html" not in reply.text.lower()

    async def test_group_tags_only_of_the_active_group(self, server: AsgiServer) -> None:
        async with client_of(server) as client:
            await sign_in(client, "ada", "adapw", group="stores")
            page = await Page.open(client, "/stock")
            assert "error" not in await page.main()
            assert await page.call("who") == {
                "identity": "ada", "group": "stores", "tags": ["WAREHOUSE"]}
            assert await page.outcome("reasons") == "not_authorized"

    async def test_two_sessions_with_different_groups(self, server: AsgiServer) -> None:
        async with client_of(server) as first, client_of(server) as second:
            await sign_in(first, "ada", "adapw", group="stores")
            await sign_in(second, "ada", "adapw", group="office")
            first_page = await Page.open(first, "/stock")
            second_page = await Page.open(second, "/stock")
            assert (await first_page.call("who"))["group"] == "stores"
            assert await second_page.outcome("who") == "not_authorized"
            assert await second_page.call("reasons") == "Inventory count"

    async def test_personal_tags_without_groups(self, server: AsgiServer) -> None:
        async with client_of(server) as client:
            signed = await sign_in(client, "plain", "plainpw")
            assert signed["identity"] == "plain"
            page = await Page.open(client, "/stock")
            assert await page.call("who") == {"identity": "plain", "group": None, "tags": ["WAREHOUSE"]}

    async def test_logout_closes_the_page_access(self, server: AsgiServer) -> None:
        async with client_of(server) as client:
            await sign_in(client, "solo", "solopw")
            page = await Page.open(client, "/stock")
            assert (await page.call("who"))["group"] == "stores"
            assert (await client.post("/_auth/logout", headers={"origin": HOST})).status_code == 200
            assert await page.outcome("who") == "not_authenticated"


class TestLoginPage:
    async def test_no_icon_and_no_links_by_default(self, server: AsgiServer) -> None:
        async with client_of(server) as client:
            login = await Page.open(client, "/_auth/ui", "/login")
            source = (await login.envelope("main", content_type="source")).text
            for element_id in ("login-icon", "login-forgot", "login-register", "login-providers"):
                assert element_id not in source

    async def test_icon_and_links_when_configured(self, tmp_path: Path) -> None:
        built = build_server(tmp_path, login_icon="/static/brand.svg",
                             forgot_password_url="/help/password", register_url="/join")
        await start_server(built)
        async with client_of(built) as client:
            login = await Page.open(client, "/_auth/ui", "/login")
            source = (await login.envelope("main", content_type="source")).text
            for text in ("login-icon", "/static/brand.svg", "login-forgot", "/help/password",
                         "login-register", "/join"):
                assert text in source

    async def test_password_off_leaves_only_the_providers(self, tmp_path: Path) -> None:
        built = build_server(tmp_path, login={"password": False}, oidc={"google": PROVIDER},
                             external_url="https://shop.example.com",
                             forgot_password_url="/help/password", register_url="/join")
        await start_server(built)
        async with client_of(built) as client:
            login = await Page.open(client, "/_auth/ui", "/login")
            source = (await login.envelope("main", content_type="source")).text
            for element_id in PASSWORD_ELEMENTS:
                assert element_id not in source
            for text in ("login-provider-oidc:google", "login-register", "login-cancel"):
                assert text in source

    async def test_password_off_keeps_the_form_for_the_temporary_administrator(
        self, tmp_path: Path
    ) -> None:
        built = build_server(tmp_path, seeded=False, login={"password": False})
        await start_server(built)
        async with client_of(built) as client:
            login = await Page.open(client, "/_auth/ui", "/login")
            source = (await login.envelope("main", content_type="source")).text
            for element_id in ("login-identity", "login-password", "login-submit"):
                assert element_id in source

    async def test_the_login_page_is_public(self, server: AsgiServer) -> None:
        async with client_of(server) as client:
            login = await Page.open(client, "/_auth/ui", "/login")
            assert "error" not in await login.main()
            state = await login.call("session_state")
            assert (state["identity"], state["group"]) == ("", "")

    async def test_groups_only_after_valid_credentials(self, server: AsgiServer) -> None:
        async with client_of(server) as client:
            login = await Page.open(client, "/_auth/ui", "/login")
            wrong = await login.call("check_credentials", identity="ada", password="bad")
            assert "groups" not in wrong and wrong["error"]
            checked = await login.call("check_credentials", identity="ada", password="adapw")
            assert checked["groups"] == "stores,office"
            assert await session_state(client) == {"identity": None, "group": None}

    async def test_many_groups_need_a_choice(self, server: AsgiServer) -> None:
        async with client_of(server) as client:
            login = await Page.open(client, "/_auth/ui", "/login")
            checked = await login.call("check_credentials", identity="ada", password="adapw")
            refused = await login.call("confirm_group", challenge=checked["challenge"], group="")
            assert refused["error"] == "Select a group"
            assert await session_state(client) == {"identity": None, "group": None}
            chosen = await login.call("confirm_group", challenge=checked["challenge"], group="office")
            assert chosen["group"] == "office"
            assert await session_state(client) == {"identity": "ada", "group": "office"}

    async def test_cancel_leaves_the_session_anonymous(self, server: AsgiServer) -> None:
        async with client_of(server) as client:
            login = await Page.open(client, "/_auth/ui", "/login")
            checked = await login.call("check_credentials", identity="ada", password="adapw")
            assert await login.call("cancel_attempt", challenge=checked["challenge"]) is True
            late = await login.call("confirm_group", challenge=checked["challenge"], group="stores")
            assert late["error"]
            assert await session_state(client) == {"identity": None, "group": None}

    async def test_sign_out_from_the_page(self, server: AsgiServer) -> None:
        async with client_of(server) as client:
            await sign_in(client, "solo", "solopw")
            login = await Page.open(client, "/_auth/ui", "/login")
            assert await login.call("sign_out") is True
            assert await session_state(client) == {"identity": None, "group": None}

    async def test_cross_origin_call_is_refused(self, server: AsgiServer) -> None:
        async with client_of(server) as client:
            login = await Page.open(client, "/_auth/ui", "/login")
            answer = await login.envelope("check_credentials", {"identity": "ada", "password": "adapw"},
                                          origin="https://evil.example")
            assert answer.status_code == 403
            assert await session_state(client) == {"identity": None, "group": None}


class TestAdministration:
    async def test_admin_page_refuses_others(self, server: AsgiServer) -> None:
        async with client_of(server) as client:
            admin = await Page.open(client, "/_auth/ui")
            assert (await admin.main())["error"]["code"] == "not_authenticated"
            assert await admin.outcome("user_rows") == "not_authenticated"
            await sign_in(client, "solo", "solopw")
            assert (await admin.main())["error"]["code"] == "not_authorized"
            assert await admin.outcome("user_save", record={"identity": "x"}) == "not_authorized"

    async def test_users_groups_and_tags(self, server: AsgiServer) -> None:
        async with client_of(server) as client:
            await sign_in(client, "root", "rootpw")
            admin = await Page.open(client, "/_auth/ui")
            assert "error" not in await admin.main()
            saved = await admin.call("tag_save", record={
                "locked": False, "code": "REPORTS", "description": "Read reports", "parent": ""})
            assert saved["ok"] is True
            saved = await admin.call("group_save", record={
                "locked": False, "code": "analysts", "description": "", "tags": "REPORTS",
                "members": "solo"})
            assert saved["ok"] is True
            saved = await admin.call("user_save", record={
                "locked": False, "identity": "bob", "email": "", "status": "confirmed",
                "groups": "analysts", "primary_group": "analysts", "tags": "",
                "password": "bobpw", "password_confirm": "bobpw"})
            assert saved["ok"] is True
            store = server.applications["_auth"].store
            assert store.get_user("bob")["groups"] == ["analysts"]
            assert "analysts" in store.get_user("solo")["groups"]
            unknown = await admin.call("user_save", record={
                "locked": True, "identity": "bob", "email": "", "status": "confirmed",
                "groups": "nowhere", "primary_group": "", "tags": ""})
            assert unknown["ok"] is False and "nowhere" in unknown["error"]
            rows = await admin.call("user_rows")
            assert "bob" in [row.attr["identity"] for row in rows]
            assert (await admin.call("tag_delete", code="REPORTS"))["ok"] is False

    async def test_api_token_key_shown_once(self, server: AsgiServer) -> None:
        async with client_of(server) as client:
            await sign_in(client, "root", "rootpw")
            admin = await Page.open(client, "/_auth/ui")
            issued = await admin.call("token_issue", record={
                "user": "root", "all_tags": True, "tags": "", "expires": ""})
            key = issued["key"]
            assert key.startswith("gak_")
            bearer = {"authorization": f"Bearer {key}"}
            assert (await client.get("/_auth/users/list", headers=bearer)).status_code == 200
            rows = await admin.call("token_rows")
            key_id = next(iter(rows)).attr["key_id"]
            assert key_id in key
            record = await admin.call("token_record", key=key_id)
            assert key not in [record[name] for name in record.keys()]
            missing = await admin.call("token_revoke", key_id="gak_missing")
            assert missing["ok"] is False
            assert (await admin.call("token_revoke", key_id=key_id))["ok"] is True
            async with client_of(server) as other:
                assert (await other.get("/_auth/users/list", headers=bearer)).status_code == 401


class TestFirstAdministrator:
    async def test_from_an_empty_store_to_a_permanent_administrator(self, tmp_path: Path) -> None:
        key = Fernet.generate_key().decode()
        server = build_server(tmp_path, seeded=False, key=key)
        await start_server(server)
        store = server.applications["_auth"].store
        temporary = store.get_user("_temporary_admin")
        assert temporary is not None
        password = "temporary-pw"
        store.save_user({**temporary, "password_hash": store.hash_password(password)})
        async with client_of(server) as client:
            await sign_in(client, "_temporary_admin", password)
            admin = await Page.open(client, "/_auth/ui")
            no_password = await admin.call("user_save", record={
                "locked": False, "identity": "boss", "email": "", "status": "confirmed",
                "groups": "", "primary_group": "", "tags": "AUTH_ADMIN",
                "password": "", "password_confirm": ""})
            assert no_password["ok"] is False
            saved = await admin.call("user_save", record={
                "locked": False, "identity": "boss", "email": "", "status": "confirmed",
                "groups": "", "primary_group": "", "tags": "AUTH_ADMIN",
                "password": "bosspw", "password_confirm": "bosspw"})
            assert saved["ok"] is True and saved["signed_out"] is True
            assert store.get_user("_temporary_admin") is None
            assert await admin.outcome("user_rows") == "not_authenticated"
        restarted = build_server(tmp_path, seeded=False, key=key)
        await start_server(restarted)
        assert restarted.applications["_auth"].store.get_user("_temporary_admin") is None
        async with client_of(restarted) as client:
            await sign_in(client, "boss", "bosspw")
            admin = await Page.open(client, "/_auth/ui")
            assert "error" not in await admin.main()
