# Copyright 2026 Softwell S.r.l. - SPDX-License-Identifier: Apache-2.0
"""Run explicitly with pytest in the auth-ui job, which installs Chromium."""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import Route, expect, sync_playwright

from tests.auth_app.test_auth_ui import build_server


@pytest.fixture
async def site_url(tmp_path: Path):
    """Serve the same throwaway, file-backed site as the HTTP contract tests."""
    app = build_server(tmp_path)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(15):
                while not server.started or not all(app.is_enabled(code) for code in app.applications):
                    assert not task.done(), "Site did not start"
                    await asyncio.sleep(0.02)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=10)


async def test_dialog_cancellation_and_confirmation(site_url: str):
    await asyncio.to_thread(exercise_dialog, site_url)


def exercise_dialog(site_url: str):
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        page = browser.new_page()
        page.set_default_timeout(10000)
        dialog = page.locator("dialog.kajenn-login-dialog")
        frame = page.frame_locator("dialog iframe")
        calls = []
        main_pages = []
        navigations = []
        page.on("framenavigated", lambda f: navigations.append(f.url) if f == page.main_frame else None)
        interrupt = None

        def escape():
            dialog.evaluate("d => d.dispatchEvent(new Event('cancel', {cancelable: true}))")

        def handle(route: Route):
            request = route.request.post_data_json
            name = request["name"]
            if name == "main" and route.request.frame == page.main_frame:
                main_pages.append(request["pageId"])
            calls.append(name)
            if name != interrupt:
                route.continue_()
                return
            # Hold the reply while Escape reaches the frame. In particular a
            # completed confirmation must never leave the parent anonymous.
            response = route.fetch()
            escape()
            expect(dialog).to_be_visible()
            route.fulfill(response=response)

        page.route("**/gramlot/rpc", handle)
        url = site_url + "/stock/?filter=available"
        page.goto(url)

        def submit(identity="ada", password="adapw"):
            frame.locator("#login-identity input").fill(identity)
            frame.locator("#login-password input").fill(password)
            frame.locator("#login-submit button").click()

        def reopen(count):
            expect(dialog).to_have_count(0)
            assert calls.count("cancel_attempt") == count
            assert "confirm_group" not in calls
            assert len(main_pages) == 1
            retry = page.get_by_role("button", name="Sign in")
            expect(retry).to_be_focused()
            retry.click()

        submit()
        expect(frame.locator("#login-group")).to_be_visible()
        escape()
        reopen(1)

        submit()
        expect(frame.locator("#login-group")).to_be_visible()
        frame.locator("#login-submit button").press("Escape")
        reopen(2)

        interrupt = "check_credentials"
        submit("solo", "solopw")
        reopen(3)

        interrupt = "confirm_group"
        submit()
        group = frame.locator("#login-group input")
        group.fill("stores")
        frame.get_by_text("stores", exact=True).first.click()
        expect(group).to_have_value("stores")
        # The inner button advertises Gramlot's brief double-click guard via aria-disabled.
        expect(frame.locator("#login-submit button")).to_be_enabled()
        frame.locator("#login-submit button").click()
        expect(page.get_by_role("heading", name="ada")).to_be_visible()
        assert calls.count("cancel_attempt") == 3
        assert calls.count("confirm_group") == 1
        # The protected page resumes the same main call, without a second navigation.
        assert navigations == [url]
        assert len(main_pages) == 2 and main_pages[0] == main_pages[1]
        expect(dialog).to_have_count(0)
        expect(page.locator(".kajenn-login-panel")).to_have_count(0)
        browser.close()
