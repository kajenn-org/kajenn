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

"""Contract tests of the two-step login, logout and the browser origin rule of ``/_auth``.

Every test drives a real ``AsgiServer`` at the ASGI level. A browser is a
cookie jar: each test keeps the session token it receives and sends it back.
The tests read what a caller sees: HTTP status, JSON answers, ``Set-Cookie``,
and the identity a later request gets.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet

from tests.auth_app.test_auth_application import (
    auth_store,
    make_server,
    payload,
    seed,
    set_cookie_token,
    status,
    user,
)
from tests.conftest import start_server
from tests.storage_support import MemoryAuthStore, site_mounts

from kajenn import AsgiServer, BaseApplication
from kajenn.auth_app import AuthApplicationBase
from kajenn.auth_app import interactive_login
from kajenn.types import Message, Scope


class Browser:
    """One cookie jar against ``server``: it keeps the session token it receives."""

    def __init__(self, server: Any, host: str = "app.localhost") -> None:
        self.server = server
        self.host = host
        self.token: str | None = None

    async def send(
        self,
        path: str,
        method: str = "POST",
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> list[Message]:
        """One request with the jar's cookie; a new token in the answer replaces it."""
        raw_headers = [(b"host", self.host.encode())]
        raw = b""
        if body is not None:
            raw_headers.append((b"content-type", b"application/json"))
            raw = json.dumps(body).encode()
        if self.token is not None:
            raw_headers.append((b"cookie", f"session_id={self.token}".encode()))
        for name, value in (headers or {}).items():
            raw_headers.append((name.lower().encode(), value.encode()))
        path, _, query = path.partition("?")
        scope: Scope = {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": query.encode(),
            "headers": raw_headers,
        }
        sent: list[Message] = []

        async def receive() -> Message:
            return {"type": "http.request", "body": raw, "more_body": False}

        async def record(message: Message) -> None:
            sent.append(message)

        await self.server(scope, receive, record)
        token = set_cookie_token(sent)
        if token is not None:
            self.token = token
        return sent

    async def post(self, path: str, **body: Any) -> dict[str, Any]:
        """POST a JSON body; the JSON answer."""
        answer: dict[str, Any] = payload(await self.send(path, body=body))
        return answer

    async def check(self, identity: str, password: str) -> dict[str, Any]:
        """Step 1 of the two-step login."""
        return await self.post(
            "/_auth/login", identity=identity, password=password, check_only=True
        )

    async def state(self) -> dict[str, Any]:
        """``/_auth/session_state`` of the jar's session."""
        answer: dict[str, Any] = payload(await self.send("/_auth/session_state", "GET"))
        return answer

    @property
    def session(self) -> Any:
        """The server session of the jar's token, or None."""
        return self.server.session_store.get_by_token(self.token) if self.token else None


async def started(tmp_path: Path, **kwargs: Any) -> Any:
    """A started server seeded as ``test_auth_application.seed``, plus ``solo``."""
    server = make_server(tmp_path, AuthApplicationBase, **kwargs)
    await start_server(server)
    seed(server)
    store = auth_store(server)
    store.save_user(user(store, "solo", "single", groups=["ops"], tags=["OWN"]))
    return server


class TestCheck:
    async def test_a_refused_check_attaches_nothing_and_keeps_no_pending_login(
        self, tmp_path: Path
    ) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        for identity, password in (
            ("alice", "wrong"),
            ("ghost", "x"),
            ("", "x"),
            ("mallory", "evil"),
            ("robot", "botpw"),
        ):
            answer = await browser.check(identity, password)
            assert "error" in answer
            assert "challenge" not in answer
            assert "groups" not in answer
        assert browser.session.data[interactive_login.PENDING_LOGIN_KEY] is None
        assert (await browser.state())["identity"] is None

    async def test_a_valid_check_does_not_authenticate_the_session(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        await browser.state()
        token_before = browser.token
        answer = await browser.check("alice", "wonder")
        assert answer["groups"] == ["staff", "ops"]
        assert answer["primary_group"] == "staff"
        assert answer["expires_in"] == interactive_login.CHALLENGE_SECONDS
        assert "session_id" not in answer
        assert browser.token == token_before
        assert (await browser.state()) == {"identity": None, "group": None}

    async def test_a_locked_identity_is_refused_at_check(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        for _ in range(5):
            await browser.check("alice", "wrong")
        answer = await browser.check("alice", "wonder")
        assert answer == {"error": "Too many failed attempts"}

    async def test_answers_are_not_stored_by_caches(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        sent = await browser.send(
            "/_auth/login", body={"identity": "alice", "password": "wonder", "check_only": True}
        )
        start = next(m for m in sent if m["type"] == "http.response.start")
        assert (b"cache-control", b"no-store") in start["headers"]


class TestConfirm:
    async def test_zero_groups_give_the_personal_tags_only(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        store = auth_store(server)
        store.save_user(user(store, "lone", "pw", tags=["OWN"]))
        browser = Browser(server)
        check = await browser.check("lone", "pw")
        assert check["groups"] == []
        answer = await browser.post("/_auth/confirm_login", challenge=check["challenge"])
        assert answer == {"identity": "lone", "group": None, "tags": ["OWN"], "groups": []}
        assert (await browser.state()) == {"identity": "lone", "group": None}

    async def test_one_group_is_selected_without_a_choice(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        check = await browser.check("solo", "single")
        answer = await browser.post("/_auth/confirm_login", challenge=check["challenge"])
        assert answer["group"] == "ops"
        assert sorted(answer["tags"]) == ["OPS_DEPLOY", "OWN"]

    async def test_several_groups_need_a_choice_even_with_a_primary_group(
        self, tmp_path: Path
    ) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        check = await browser.check("alice", "wonder")
        missing = await browser.post("/_auth/confirm_login", challenge=check["challenge"])
        assert missing == {"error": "Select a group", "groups": ["staff", "ops"]}
        assert (await browser.state())["identity"] is None
        answer = await browser.post(
            "/_auth/confirm_login", challenge=check["challenge"], group="ops"
        )
        assert answer["group"] == "ops"
        assert sorted(answer["tags"]) == ["OPS_DEPLOY", "OWN"]
        assert "STAFF_READ" not in answer["tags"]

    async def test_confirmation_renews_the_token_and_the_old_one_is_useless(
        self, tmp_path: Path
    ) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        check = await browser.check("solo", "single")
        old_token = browser.token
        await browser.post("/_auth/confirm_login", challenge=check["challenge"])
        assert browser.token != old_token
        assert server.session_store.get_by_token(old_token) is None
        stale = Browser(server)
        stale.token = old_token
        assert (await stale.state())["identity"] is None

    @pytest.mark.parametrize("group", ["staff_not_mine", "admins"])
    async def test_a_foreign_group_consumes_the_challenge(
        self, tmp_path: Path, group: str
    ) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        check = await browser.check("alice", "wonder")
        answer = await browser.post(
            "/_auth/confirm_login", challenge=check["challenge"], group=group
        )
        assert answer == {"error": "Sign in again"}
        again = await browser.post(
            "/_auth/confirm_login", challenge=check["challenge"], group="ops"
        )
        assert again == {"error": "Sign in again"}
        assert (await browser.state())["identity"] is None

    async def test_a_reused_challenge_is_refused(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        check = await browser.check("solo", "single")
        assert "error" not in await browser.post(
            "/_auth/confirm_login", challenge=check["challenge"]
        )
        await browser.post("/_auth/logout")
        assert await browser.post("/_auth/confirm_login", challenge=check["challenge"]) == {
            "error": "Sign in again"
        }

    async def test_a_challenge_of_another_session_is_refused(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        owner, thief = Browser(server), Browser(server)
        check = await owner.check("solo", "single")
        await thief.state()
        answer = await thief.post("/_auth/confirm_login", challenge=check["challenge"])
        assert answer == {"error": "Sign in again"}
        assert (await thief.state())["identity"] is None
        assert "error" not in await owner.post(
            "/_auth/confirm_login", challenge=check["challenge"]
        )

    @pytest.mark.parametrize("challenge", ["", "malformed", "x" * 500])
    async def test_a_malformed_challenge_is_refused(self, tmp_path: Path, challenge: str) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        await browser.check("solo", "single")
        answer = await browser.post("/_auth/confirm_login", challenge=challenge)
        assert answer == {"error": "Sign in again"}

    async def test_an_expired_challenge_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        now = [1_000_000.0]
        monkeypatch.setattr(interactive_login.time, "time", lambda: now[0])
        check = await browser.check("solo", "single")
        now[0] += interactive_login.CHALLENGE_SECONDS
        answer = await browser.post("/_auth/confirm_login", challenge=check["challenge"])
        assert answer == {"error": "Sign in again"}

    async def test_a_new_check_supersedes_the_pending_login(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        first = await browser.check("solo", "single")
        second = await browser.check("alice", "wonder")
        assert await browser.post("/_auth/confirm_login", challenge=first["challenge"]) == {
            "error": "Sign in again"
        }
        answer = await browser.post(
            "/_auth/confirm_login", challenge=second["challenge"], group="staff"
        )
        assert answer["identity"] == "alice"

    @pytest.mark.parametrize(
        "change",
        [
            {"status": "banned"},
            {"status": "waiting"},
            {"groups": ["staff"], "primary_group": "staff"},
            {"groups": ["staff", "ops", "admins"]},
        ],
    )
    async def test_a_change_of_the_user_before_confirmation_is_refused(
        self, tmp_path: Path, change: dict[str, Any]
    ) -> None:
        server = await started(tmp_path)
        store = auth_store(server)
        browser = Browser(server)
        check = await browser.check("alice", "wonder")
        store.save_user({**store.get_user("alice"), **change})
        answer = await browser.post(
            "/_auth/confirm_login", challenge=check["challenge"], group="staff"
        )
        assert answer == {"error": "Sign in again"}
        assert (await browser.state())["identity"] is None

    async def test_a_password_change_before_confirmation_is_refused(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        store = auth_store(server)
        browser = Browser(server)
        check = await browser.check("solo", "single")
        record = store.get_user("solo")
        record["password_hash"] = store.hash_password("changed")
        store.save_user(record)
        answer = await browser.post("/_auth/confirm_login", challenge=check["challenge"])
        assert answer == {"error": "Sign in again"}

    async def test_a_user_deleted_before_confirmation_is_refused(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        check = await browser.check("solo", "single")
        auth_store(server).delete_user("solo")
        answer = await browser.post("/_auth/confirm_login", challenge=check["challenge"])
        assert answer == {"error": "Sign in again"}

    async def test_a_group_without_record_is_never_offered(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        store = auth_store(server)
        store.save_user(user(store, "twin", "pw", groups=["ghost", "ops"]))
        browser = Browser(server)
        check = await browser.check("twin", "pw")
        assert check["groups"] == ["ops"]
        refused = await browser.post(
            "/_auth/confirm_login", challenge=check["challenge"], group="ghost"
        )
        assert refused == {"error": "Sign in again"}
        check = await browser.check("twin", "pw")
        answer = await browser.post("/_auth/confirm_login", challenge=check["challenge"])
        assert answer["group"] == "ops"

    async def test_concurrent_confirmations_give_at_most_one_sign_in(
        self, tmp_path: Path
    ) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        check = await browser.check("solo", "single")
        token = browser.token
        jars = [Browser(server) for _ in range(4)]
        for jar in jars:
            jar.token = token
        answers = await asyncio.gather(
            *(jar.post("/_auth/confirm_login", challenge=check["challenge"]) for jar in jars)
        )
        assert sum("error" not in answer for answer in answers) == 1


class TestCancel:
    async def test_cancel_deletes_the_matching_pending_login(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        check = await browser.check("solo", "single")
        assert await browser.post("/_auth/cancel_login", challenge=check["challenge"]) == {
            "cancelled": True
        }
        assert await browser.post("/_auth/confirm_login", challenge=check["challenge"]) == {
            "error": "Sign in again"
        }
        assert (await browser.state())["identity"] is None

    async def test_a_late_cancel_of_an_older_check_keeps_the_newer_one(
        self, tmp_path: Path
    ) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        old = await browser.check("solo", "single")
        new = await browser.check("solo", "single")
        assert await browser.post("/_auth/cancel_login", challenge=old["challenge"]) == {
            "cancelled": False
        }
        assert "error" not in await browser.post(
            "/_auth/confirm_login", challenge=new["challenge"]
        )

    async def test_cancel_after_confirmation_keeps_the_sign_in(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        check = await browser.check("solo", "single")
        await browser.post("/_auth/confirm_login", challenge=check["challenge"])
        assert await browser.post("/_auth/cancel_login", challenge=check["challenge"]) == {
            "cancelled": False
        }
        assert (await browser.state())["identity"] == "solo"


class TestSessionsAndLogout:
    async def test_two_sessions_of_one_identity_keep_their_own_group(
        self, tmp_path: Path
    ) -> None:
        server = await started(tmp_path)
        first, second = Browser(server), Browser(server)
        for browser, group in ((first, "staff"), (second, "ops")):
            check = await browser.check("alice", "wonder")
            await browser.post("/_auth/confirm_login", challenge=check["challenge"], group=group)
        assert (await first.state())["group"] == "staff"
        assert (await second.state())["group"] == "ops"
        assert await first.post("/_auth/logout") == {"status": "ok"}
        assert (await first.state())["identity"] is None
        assert (await second.state()) == {"identity": "alice", "group": "ops"}

    async def test_logout_is_post_only(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        check = await browser.check("solo", "single")
        await browser.post("/_auth/confirm_login", challenge=check["challenge"])
        sent = await browser.send("/_auth/logout", "GET")
        assert status(sent) == 405
        assert (await browser.state())["identity"] == "solo"

    async def test_logout_ignores_a_session_parameter(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        victim, caller = Browser(server), Browser(server)
        check = await victim.check("solo", "single")
        await victim.post("/_auth/confirm_login", challenge=check["challenge"])
        sent = await caller.send(
            "/_auth/logout?session_id=" + victim.session.id, body={"session_id": victim.session.id}
        )
        assert status(sent) == 400
        assert (await victim.state())["identity"] == "solo"

    async def test_the_old_token_after_logout_and_back_leads_nowhere(
        self, tmp_path: Path
    ) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        check = await browser.check("solo", "single")
        await browser.post("/_auth/confirm_login", challenge=check["challenge"])
        signed_in = browser.token
        await browser.post("/_auth/logout")
        replay = Browser(server)
        replay.token = signed_in
        assert (await replay.state())["identity"] is None


class TestOrigin:
    @pytest.mark.parametrize(
        "headers",
        [
            {"origin": "https://evil.example"},
            {"origin": "https://other.app.localhost"},
            {"origin": "null"},
            {"sec-fetch-site": "cross-site"},
            {"sec-fetch-site": "same-site", "origin": "https://app.localhost"},
        ],
    )
    async def test_a_cross_origin_login_is_refused_without_effects(
        self, tmp_path: Path, headers: dict[str, str]
    ) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        await browser.state()
        sent = await browser.send(
            "/_auth/login", body={"identity": "solo", "password": "single"}, headers=headers
        )
        assert status(sent) == 403
        assert (await browser.state())["identity"] is None
        assert auth_store(server).get_login_failures("solo") is None

    async def test_a_same_origin_browser_login_is_accepted(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        sent = await browser.send(
            "/_auth/login",
            body={"identity": "solo", "password": "single"},
            headers={"origin": "https://app.localhost", "sec-fetch-site": "same-origin"},
        )
        assert status(sent) == 200
        assert (await browser.state())["identity"] == "solo"

    async def test_the_external_url_origin_is_accepted(self, tmp_path: Path) -> None:
        server = AsgiServer(
            applications=[(AuthApplicationBase, {}), (BaseApplication, {"mount": ""})],
            storage=site_mounts(tmp_path),
            storage_key=Fernet.generate_key().decode(),
            external_url="https://public.example/",
        )
        await start_server(server)
        seed(server)
        browser = Browser(server, host="internal:8000")
        sent = await browser.send(
            "/_auth/login",
            body={"identity": "root", "password": "rootpw"},
            headers={"origin": "https://public.example"},
        )
        assert status(sent) == 200

    async def test_a_cross_origin_management_write_is_refused(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        await browser.post("/_auth/login", identity="root", password="rootpw")
        sent = await browser.send(
            "/_auth/users/create_user?identity=eve",
            body={"status": "confirmed"},
            headers={"origin": "https://evil.example"},
        )
        assert status(sent) == 403
        assert auth_store(server).get_user("eve") is None
        sent = await browser.send(
            "/_auth/users/create_user?identity=eve", body={"status": "confirmed"}
        )
        assert status(sent) == 200
        assert auth_store(server).get_user("eve") is not None

    async def test_a_credential_header_is_not_a_browser_request(self, tmp_path: Path) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        sent = await browser.send(
            "/_auth/users/create_user?identity=eve",
            body={},
            headers={
                "origin": "https://tool.example",
                "authorization": "Basic cm9vdDpyb290cHc=",
            },
        )
        assert status(sent) == 200
        assert auth_store(server).get_user("eve") is not None


class TestManagementReferences:
    async def test_an_unknown_group_is_refused_and_nothing_is_written(
        self, tmp_path: Path
    ) -> None:
        server = await started(tmp_path)
        browser = Browser(server)
        await browser.post("/_auth/login", identity="root", password="rootpw")
        answer = await browser.post(
            "/_auth/users/save?identity=solo", groups=["ops", "ghost"]
        )
        assert answer == {"error": "Unknown groups: ghost"}
        assert auth_store(server).get_user("solo")["groups"] == ["ops"]
        answer = await browser.post("/_auth/users/create_user?identity=new", groups=["ghost"])
        assert answer == {"error": "Unknown groups: ghost"}
        assert auth_store(server).get_user("new") is None


class TestInjectedStore:
    async def test_the_same_protocol_runs_on_an_injected_store(self, tmp_path: Path) -> None:
        server = await started(tmp_path, store={"store_class": MemoryAuthStore})
        assert isinstance(auth_store(server), MemoryAuthStore)
        browser = Browser(server)
        check = await browser.check("alice", "wonder")
        answer = await browser.post(
            "/_auth/confirm_login", challenge=check["challenge"], group="ops"
        )
        assert answer["identity"] == "alice"
        await browser.post("/_auth/logout")
        await browser.post("/_auth/login", identity="root", password="rootpw")
        created = await browser.post(
            "/_auth/users/create_user?identity=dora",
            password="pw",
            password_confirm="pw",
            groups=["staff"],
        )
        assert created["identity"] == "dora"
        assert auth_store(server).get_user("dora")["groups"] == ["staff"]
