# Copyright 2026 Softwell S.r.l.
# Licensed under the Apache License, Version 2.0.

"""Public HTTP and MCP management paths for one remote process."""

import asyncio
import json

import httpx

from kajenn import Avatar
from tests.conftest import running
from tests.server_app.test_runtime_metrics import RECIPE, write_config


async def test_restart_one_remote_through_mcp(tmp_path):
    recipe = RECIPE + """
        apps.application(code="control", app_class=Billing, spawner="subprocess")
"""
    async with running(write_config(tmp_path, recipe)) as server:
        store = server.applications["_auth"].store
        for user, tag in (("operator", "SERVER_ADMIN"), ("viewer", "SERVER_METRICS"),
                          ("inventory", "SERVER_INVENTORY")):
            store.save_user({"identity": user, "status": "confirmed", "tags": [tag]})
        admin = store.issue_token("operator", ["SERVER_ADMIN"])
        viewer = store.issue_token("viewer", ["SERVER_METRICS"])
        inventory = store.issue_token("inventory", ["SERVER_INVENTORY"])
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server), base_url="https://test:8443"
        ) as client:
            async def rpc(method, params, token):
                headers = {"Accept": "application/json, text/event-stream"}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                response = await client.post(
                    "/_server/_meta/mcp", headers=headers,
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                )
                return response.json()

            async def invoke(name, args, token=admin):
                return await rpc("tools/call", {"name": name, "arguments": args}, token)

            async def pids():
                answer = await invoke("applications.list", {})
                rows = json.loads(answer["result"]["content"][0]["text"])
                return {row["code"]: row["pid"] for row in rows if row["remote"]}

            restart = "applications.restart"
            for token in ("", viewer, inventory, admin):
                tools = (await rpc("tools/list", {}, token))["result"]["tools"]
                names = {tool["name"] for tool in tools}
                assert (restart in names) == (token == admin)
                assert ("applications.list" in names) == (token == admin)
                if token != admin:
                    denied = await invoke(restart, {"code": "billing"}, token)
                    assert "error" in denied or denied["result"]["isError"]
            before = await pids()
            secrets = dict(server.kbus_dispatcher.secrets)
            joined = dict(server._joined_connections)
            assert before["billing"] and before["control"]
            for code in ("_server", "missing", "_auth"):
                denied = await invoke(restart, {"code": code})
                assert "error" in denied or denied["result"]["isError"]
            assert await pids() == before
            headers = {"Authorization": f"Bearer {admin}"}
            url = "/_server/applications/restart"
            assert (await client.get(url, params={"code": "billing"}, headers=headers)).status_code == 405
            result = await invoke(restart, {"code": "billing"})
            assert result["result"]["structuredContent"] == {"code": "billing", "state": "restarting"}
            duplicate = await client.post(url, json={"code": "billing"}, headers=headers)
            assert duplicate.status_code == 409
            async with asyncio.timeout(15):
                while True:
                    after = await pids()
                    assert after["control"] == before["control"]
                    if after["billing"] and after["billing"] != before["billing"]:
                        break
                    await asyncio.sleep(0.05)
            assert server.kbus_dispatcher.secrets["billing"] != secrets["billing"]
            assert server.kbus_dispatcher.secrets["control"] == secrets["control"]
            assert server._joined_connections["billing"] != joined["billing"]
            assert server._joined_connections["control"] == joined["control"]
            for code in ("billing", "control"):
                assert (await client.get(f"/{code}/state")).json() == {"pid": after[code]}


async def test_revoked_admin_cannot_restart_a_child(tmp_path):
    async with running(write_config(tmp_path, RECIPE)) as server:
        store = server.applications["_auth"].store
        for user, tag in (("operator", "SERVER_ADMIN"), ("security", "AUTH_ADMIN")):
            store.save_user({"identity": user, "status": "confirmed", "tags": [tag]})
        key = store.issue_token("operator", ["SERVER_ADMIN"])
        security = store.issue_token("security", ["AUTH_ADMIN"])
        operator = {"Authorization": f"Bearer {key}"}
        manager = {"Authorization": f"Bearer {security}"}
        before = server.kbus_pids["billing"]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server), base_url="https://test:8443"
        ) as client:
            listing = "/_server/applications/list"
            url = "/_server/applications/restart"
            body = {"code": "billing"}
            rows = (await client.get(listing, headers=operator)).json()
            assert any(r["code"] == "billing" and r["can_restart"] for r in rows)
            assert (await client.post(url, headers=manager, json=body)).status_code == 403
            key_id = key.removeprefix("gak_").partition("_")[0]
            revoked = await client.post("/_auth/tokens/revoke", params={"key_id": key_id},
                                        headers=manager)
            assert revoked.status_code == 200 and revoked.json()["revoked"]
            assert (await client.post(url, headers=operator, json=body)).status_code == 401
            assert (await client.get(listing, headers=operator)).status_code == 401
            assert (await client.get("/billing/state")).json() == {"pid": before}


async def test_inventory_and_browser_boundaries(tmp_path):
    recipe = RECIPE + """
        management = apps.application(code="_server")
        auth_rules = management.plugin_configuration(plugin="auth")
        auth_rules.configure(route="applications/list", rule="SERVER_ADMIN|SERVER_INVENTORY")
        auth_rules.configure(route="applications/restart", rule="SERVER_ADMIN|SERVER_INVENTORY")
        apps.application(code="local", app_class=Billing)
"""
    async with running(write_config(tmp_path, recipe)) as server:
        store = server.applications["_auth"].store
        store.save_user({"identity": "reader", "status": "confirmed", "tags": ["SERVER_INVENTORY"]})
        token = store.issue_token("reader", ["SERVER_INVENTORY"])
        reader = {"Authorization": f"Bearer {token}"}
        store.save_user({"identity": "operator", "status": "confirmed", "tags": ["SERVER_ADMIN"]})
        session = server.session_store.create(Avatar("operator", ["SERVER_ADMIN"]))
        before = server.kbus_pids["billing"]
        url = "/_server/applications/restart"
        listing = "/_server/applications/list"
        body = {"code": "billing"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server), base_url="https://test:8443"
        ) as client:
            response = await client.get(listing, headers=reader)
            assert response.status_code == 200, response.text
            assert all(not row["can_restart"] and row["pid"] is None for row in response.json())
            assert (await client.post(url, json=body, headers=reader)).status_code == 403
            assert (await client.post(url, json=body)).status_code == 401
            client.cookies.clear()
            client.cookies.set("session_id", session.token)
            admin = await client.get(listing)
            assert admin.status_code == 200, admin.text
            eligible = [row for row in admin.json() if row["can_restart"]]
            assert [(r["code"], r["pid"]) for r in eligible] == [("billing", before)]
            for headers in ({"Origin": "https://foreign.invalid"}, {"Sec-Fetch-Site": "cross-site"}):
                assert (await client.post(url, json=body, headers=headers)).status_code == 403
                rpc = await client.post("/_server/_meta/mcp", headers=headers, json={
                    "jsonrpc": "2.0", "method": "tools/call", "id": 1,
                    "params": {"name": "applications.restart", "arguments": body},
                })
                answer = rpc.json()
                assert "error" in answer or answer["result"]["isError"]
            for code, status in (("_server", 400), ("_auth", 400), ("local", 400), ("absent", 404)):
                assert (await client.post(url, json={"code": code})).status_code == status
            assert server.kbus_pids["billing"] == before
            accepted = await client.post(url, headers={"Origin": "https://test:8443"}, json=body)
            assert accepted.status_code == 200, accepted.text
            assert accepted.json() == {"code": "billing", "state": "restarting"}
            assert not server.can_restart_external("billing")
            assert "billing" not in server.kbus_pids
            async with asyncio.timeout(15):
                while not server.can_restart_external("billing"):
                    await asyncio.sleep(0.05)
            assert server.kbus_pids["billing"] != before


async def test_unavailable_or_failed_schedule_keeps_the_child(tmp_path, monkeypatch):
    async with running(write_config(tmp_path, RECIPE)) as server:
        store = server.applications["_auth"].store
        store.save_user({"identity": "admin", "status": "confirmed", "tags": ["SERVER_ADMIN"]})
        token = store.issue_token("admin", ["SERVER_ADMIN"])
        before = server.kbus_pids["billing"]
        spawner = server.kbus_spawners["subprocess"]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server), base_url="https://test:8443",
            headers={"Authorization": f"Bearer {token}"},
        ) as client:
            async def restart():
                return await client.post("/_server/applications/restart", json={"code": "billing"})

            server.disable_application("billing")
            assert (await restart()).status_code == 409
            server.enable_application("billing")
            with monkeypatch.context() as patch:
                patch.setattr(server, "_kbus_stopping", True)
                assert (await restart()).status_code == 409
            with monkeypatch.context() as patch:
                patch.delitem(server._joined_connections, "billing")
                assert (await restart()).status_code == 409

            def refuse(*args, **kwargs):
                raise RuntimeError("private scheduler detail")

            monkeypatch.setattr(spawner, "relaunch", refuse)
            rejected = await restart()
            assert rejected.status_code == 503
            assert "private scheduler detail" not in rejected.text
            assert server.kbus_pids["billing"] == before
            assert (await client.get("/billing/state")).json() == {"pid": before}


async def test_failed_replacement_never_reports_a_joined_worker(tmp_path, monkeypatch):
    recipe = RECIPE + """
        apps.application(code="control", app_class=Billing, spawner="subprocess")
"""
    async with running(write_config(tmp_path, recipe)) as server:
        control_pid = server.kbus_pids["control"]
        spawner = server.kbus_spawners["subprocess"]
        original = spawner.ensure

        async def fail_billing(role, **kwargs):
            if role == "application:billing":
                raise OSError("simulated launch failure")
            await original(role, **kwargs)

        monkeypatch.setattr(spawner, "ensure", fail_billing)
        server.restart_external("billing")
        assert "billing" not in server.kbus_dispatcher.secrets
        assert "billing" not in server._joined_connections
        async with asyncio.timeout(10):
            await spawner.relaunches["application:billing"]
        assert not server.can_restart_external("billing")
        assert "billing" not in server.kbus_pids
        assert server.can_restart_external("control")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server), base_url="https://test:8443"
        ) as client:
            assert (await client.get("/billing/state")).status_code == 503
            assert (await client.get("/control/state")).json() == {"pid": control_pid}
