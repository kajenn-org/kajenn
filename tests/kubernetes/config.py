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
"""The recipe of a server in Kubernetes: the application runs in a Deployment of its own."""

from __future__ import annotations

from genro_bag.resolvers import FileResolver

from kajenn.config.templates import CONFIGURATION_TEMPLATES


class Recipe(CONFIGURATION_TEMPLATES["default"]):
    def server_section(self, cfg):
        cfg.server().kbus(address="wss://0.0.0.0:9443/kbus", certfile="/certs/tls.crt",
                          keyfile="/certs/tls.key")

    def applications_section(self, cfg):
        application = cfg.applications().application(
            code="shop", mount="shop", app_class="shop:Shop", spawner="prepared",
            worker_credential=FileResolver("/secrets/shop"))
        application.parameters(title="from the recipe")
