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

"""A site with file-based authentication, its administration UI and a protected Gramlot page.

Run it with a private data directory that keeps the users across restarts::

    python examples/auth_ui/app.py --port 8000 --data /private/path/auth-demo

The first start finds no administrator: the log shows the identity and the
password of ``_temporary_admin``. Open ``/_auth/ui/``, sign in with them and
create a confirmed user with a password and the tag ``AUTH_ADMIN``. The
temporary administrator is then deleted. Open ``/warehouse/`` to see the login
dialog of an ordinary Gramlot page: it needs the tag ``WAREHOUSE``.

The applications are the ordinary ones: ``GramlotAuthApplication`` at
``/_auth`` and ``gramlot_py_server.kajenn.Application`` for the pages.
"""

import argparse
import os
from pathlib import Path

from cryptography.fernet import Fernet
from gramlot_py_server.kajenn import Application as GramlotApplication

from kajenn import AsgiServer
from kajenn.auth_app.ui import GramlotAuthApplication
from kajenn.config.templates import DefaultConfiguration

HERE = Path(__file__).parent


class WarehouseApplication(GramlotApplication):
    """The warehouse pages. They declare the tags their rules name."""

    @property
    def declared_tags(self):
        return [
            {"code": "WAREHOUSE", "description": "Read the warehouse stock"},
            {"code": "ADJUSTMENT", "description": "Read the stock adjustment reasons"},
        ]


def storage_key(data: Path) -> str:
    """The storage key of ``data``: read from ``data/storage.key``, written on the first start."""
    key_file = data / "storage.key"
    if not key_file.exists():
        key_file.write_text(Fernet.generate_key().decode())
        key_file.chmod(0o600)
    return key_file.read_text().strip()


def build_server(data: Path) -> AsgiServer:
    """The site over the private directory ``data`` (users, groups, tags and tokens)."""
    data.mkdir(parents=True, exist_ok=True)
    (data / "site").mkdir(exist_ok=True)

    class Site(DefaultConfiguration):
        def storage_mounts(self, section):
            section.local(name="site", base_path=str(data / "site"))

        def applications_section(self, cfg):
            apps = cfg.applications()
            apps.application(code="_auth", app_class=GramlotAuthApplication)
            apps.application(code="warehouse", mount="warehouse", app_class=WarehouseApplication,
                             pages=str(HERE / "warehouse")).request(body="raw")
            apps.application(code="home", mount="", app_class=GramlotApplication,
                             pages=str(HERE / "home")).request(body="raw")

    Site.storage_key = storage_key(data)
    return AsgiServer(config=Site)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--data", type=Path, required=True,
                        help="private directory for the auth records and the storage key")
    options = parser.parse_args()
    build_server(options.data.resolve()).serve(host=options.host, port=options.port)


if __name__ == "__main__":
    main()
