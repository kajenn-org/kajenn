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
"""The recipe of the server container: it names two applications that it does not have.

``Posted`` starts nothing. It writes what a process needs to start into
``/exchange``, one file for each application, and the test starts the container.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from genro_routes import route

from kajenn import RoutedApplication
from kajenn.config.templates import CONFIGURATION_TEMPLATES
from kajenn.session.avatar import Avatar
from kajenn.spawner import SPAWNERS, Spawner

EXCHANGE = Path("/exchange")


class Posted(Spawner):
    async def ensure(self, role: str, *, url: str, environment: dict[str, str]) -> None:
        self.post(role, url, environment)

    def relaunch(self, role: str, *, mint: Any) -> None:
        self.post(role, **mint())

    def post(self, role: str, url: str, environment: dict[str, str]) -> None:
        code = role.partition(":")[2]
        waiting = EXCHANGE / f".{code}"
        waiting.write_text(json.dumps({**environment, "KAJENN_KBUS_PARENT": url}))
        os.replace(waiting, EXCHANGE / code)

    def joined(self, role: str) -> None:
        """Nothing to record: the container is not of this spawner."""

    async def stop(self, role: str) -> None:
        """Nothing to stop: the container is not of this spawner."""


SPAWNERS["posted"] = Posted


class Control(RoutedApplication):
    @route()
    async def remove(self, code):
        await self.server.kbus_call("/_server/applications/remove", {"code": code},
                                    auth=Avatar("test", ["SERVER_ADMIN"]))

    @route()
    def imported(self):
        try:
            import shop  # noqa: F401
        except ModuleNotFoundError:
            return "no"
        return "yes"


class Recipe(CONFIGURATION_TEMPLATES["default"]):
    def server_section(self, cfg):
        cfg.server().kbus(
            address="wss://0.0.0.0:9443/kbus", external_address="wss://server:9443/kbus",
            certfile="/certs/server.pem", keyfile="/certs/server.key", cafile="/certs/ca.pem")

    def applications_section(self, cfg):
        apps = cfg.applications()
        apps.application(code="control", app_class=Control)
        shop = apps.application(code="shop", mount="store", app_class="shop:Shop",
                                spawner="posted")
        shop.parameters(title="from the recipe")
        apps.application(code="pages", mount="pages", app_class="shop:Pages", spawner="posted")
