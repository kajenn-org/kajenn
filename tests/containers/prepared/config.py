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
"""The recipe of a server whose applications run in containers that a platform starts.

The server starts nothing. ``/secrets`` holds one file for each application: the
credential that admits its container.
"""

from __future__ import annotations

from genro_bag.resolvers import FileResolver
from genro_routes import route

from kajenn import RoutedApplication
from kajenn.config.templates import CONFIGURATION_TEMPLATES


class Control(RoutedApplication):
    @route()
    async def forget(self):
        """Revoke every credential of the users: each process must confirm it."""
        await self.server.forget_credentials_everywhere()

    @route()
    def imported(self):
        """The server answers."""
        return "yes"


class Recipe(CONFIGURATION_TEMPLATES["default"]):
    def server_section(self, cfg):
        cfg.server().kbus(address="wss://0.0.0.0:9443/kbus", certfile="/certs/server.pem",
                          keyfile="/certs/server.key")

    def applications_section(self, cfg):
        apps = cfg.applications()
        apps.application(code="control", app_class=Control)
        for code in ("shop", "other"):
            application = apps.application(
                code=code, mount=code, app_class="shop:Shop", spawner="prepared",
                worker_credential=FileResolver(f"/secrets/{code}"))
            application.parameters(title=f"{code} from the recipe")
