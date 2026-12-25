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
"""The package of the application container: the server container does not have it."""

from __future__ import annotations

import asyncio
import os
import socket
import sys
import time

from genro_routes import route

from kajenn import RoutedApplication, SpaApplicationBase

#: A process that did not receive the configuration does not import this module.
print("shop imported", flush=True)


class Shop(RoutedApplication):
    @route()
    def state(self):
        return {"title": self.config("parameters.title"), "python": sys.version_info[:2],
                "environment": sorted(os.environ), "home": os.environ["HOME"],
                "host": socket.gethostname(), "version": os.environ["SHOP_VERSION"]}

    @route()
    async def block(self):
        """Block the event loop, as a route with a defect does."""
        time.sleep(3600)

    async def serve_websocket(self, scope, receive, send):
        await receive()
        await send({"type": "websocket.accept"})
        while (message := await receive())["type"] != "websocket.disconnect":
            await send({"type": "websocket.send", "text": message["text"]})


class SlowShop(Shop):
    async def on_startup(self):
        time.sleep(90)


class EndlessShop(Shop):
    async def on_startup(self):
        await asyncio.Event().wait()


class Pages(SpaApplicationBase):
    @route()
    def tab(self, _request=None):
        page = self.open_page(_request)
        page.store["draft"] = "saved"
        return page.page_id

    @route(channel_channels="api,wsx")
    async def notify(self, pid, _request=None):
        page = self.get_page(_request, pid)
        return await page.send_message("changed", {"draft": page.store["draft"]})
