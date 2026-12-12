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

"""The management sections of ``_auth`` as MCP tools of ``/_auth/_meta/mcp``.

An administrator with a ``gak_`` token lists, creates and changes users, tags,
groups and tokens from an MCP client. A caller without ``AUTH_ADMIN`` sees no
tool and calls none.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from tests.auth_app.test_auth_application import auth_store, started

MANAGEMENT_TOOLS = {
    "users.list", "users.get", "users.create_user", "users.save", "users.set_password", "users.delete",
    "groups.list", "groups.get", "groups.create_group", "groups.save", "groups.delete",
    "tags.list", "tags.get", "tags.create_tag", "tags.save", "tags.delete",
    "tokens.list", "tokens.issue", "tokens.revoke", "tokens.delete",
}
ACCEPT = "application/json, text/event-stream"


async def rpc(server: Any, method: str, params: dict | None = None, token: str = "") -> dict:
    """One JSON-RPC call on ``/_auth/_meta/mcp``, with ``token`` as Bearer when given."""
    headers = {"accept": ACCEPT}
    if token:
        headers["authorization"] = f"Bearer {token}"
    transport = httpx.ASGITransport(app=server)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        answer = await client.post("/_auth/_meta/mcp", headers=headers,
                                   json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    return answer.json()


async def call(server: Any, token: str, name: str, **arguments: Any) -> dict:
    """``tools/call`` of ``name``; the structured answer of the tool."""
    answer = await rpc(server, "tools/call", {"name": name, "arguments": arguments}, token)
    return answer["result"]["structuredContent"]


async def test_an_administrator_sees_every_management_tool(tmp_path: Path) -> None:
    server = await started(tmp_path)
    token = auth_store(server).issue_token("root", "*")
    tools = {tool["name"]: tool for tool in (await rpc(server, "tools/list", token=token))["result"]["tools"]}
    assert MANAGEMENT_TOOLS <= set(tools)
    assert "password_confirm" in tools["users.create_user"]["description"]


async def test_a_caller_without_auth_admin_sees_and_calls_no_tool(tmp_path: Path) -> None:
    server = await started(tmp_path)
    store = auth_store(server)
    assert (await rpc(server, "tools/list"))["result"]["tools"] == []
    token = store.issue_token("alice", ["OWN"])
    assert (await rpc(server, "tools/list", token=token))["result"]["tools"] == []
    refused = await rpc(server, "tools/call", {"name": "users.create_user",
                                               "arguments": {"identity": "eve"}}, token)
    assert "result" not in refused or refused["result"].get("isError")
    assert store.get_user("eve") is None


async def test_an_administrator_manages_users_and_tags_through_mcp(tmp_path: Path) -> None:
    server = await started(tmp_path)
    store = auth_store(server)
    token = store.issue_token("root", "*")
    created = await call(server, token, "tags.create_tag", code="SALES", body_data={"description": "Sales"})
    assert created["code"] == "SALES"
    user = await call(server, token, "users.create_user", identity="mrossi",
                      body_data={"email": "m@example.com", "tags": ["SALES"],
                                 "password": "first", "password_confirm": "first"})
    assert (user["identity"], user["tags"]) == ("mrossi", ["SALES"])
    assert "password_hash" not in user
    assert store.verify_password("mrossi", "first")
    changed = await call(server, token, "users.save", identity="mrossi", body_data={"tags": []})
    assert changed["tags"] == []
    assert (await call(server, token, "users.set_password", identity="mrossi",
                       body_data={"password": "second", "password_confirm": "second"}))["updated"]
    assert store.verify_password("mrossi", "second")
    listed = await call(server, token, "users.list")
    assert "mrossi" in {record["identity"] for record in listed["users"]}
    assert all("password_hash" not in record for record in listed["users"])
    unknown_tag = await call(server, token, "users.save", identity="mrossi", body_data={"tags": ["NOPE"]})
    assert "error" in unknown_tag
    assert json.dumps(await call(server, token, "users.delete", identity="mrossi")) == json.dumps(
        {"identity": "mrossi", "deleted": True})
