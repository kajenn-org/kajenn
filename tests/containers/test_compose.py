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
"""The Docker Compose example of the guide ``docs/guides/containers.md``, as it is written."""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import trustme

from .test_prepared_containers import ENTRY, write
from .test_two_containers import APPLICATION_IMAGE, SERVER_IMAGE, until

pytestmark = pytest.mark.skipif(
    not (SERVER_IMAGE and APPLICATION_IMAGE), reason="the two container images are not given")

TESTS = Path(__file__).parents[1]


class ComposeSite:
    """The example in a folder of its own, with the files that it names."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.name = f"kajenn-{uuid.uuid4().hex[:8]}"
        shutil.copy(TESTS / "containers/compose/compose.yaml", folder)
        shutil.copy(TESTS / "kubernetes/config.py", folder)
        for name in ("certs", "authority", "server-secrets", "shop-secret"):
            (folder / name).mkdir()
            (folder / name).chmod(0o755)
        authority = trustme.CA()
        certificate = authority.issue_cert("server")
        write(folder / "authority/ca.pem", authority.cert_pem.bytes().decode())
        write(folder / "certs/tls.crt",
              "".join(pem.bytes().decode() for pem in certificate.cert_chain_pems))
        write(folder / "certs/tls.key", certificate.private_key_pem.bytes().decode())
        self.credential("first\n")

    def credential(self, value: str) -> None:
        write(self.folder / "server-secrets/shop", value)
        write(self.folder / "shop-secret/credential", value)

    def compose(self, *words: str) -> str:
        done = subprocess.run(
            ["docker", "compose", "--project-name", self.name, *words], cwd=self.folder,
            env={**os.environ, "SITE_PORT": "0"}, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return done.stdout

    def serves(self) -> bool:
        port = self.compose("port", "server", "8080").strip().rpartition(":")[2]
        try:
            answer = httpx.get(f"http://127.0.0.1:{port}/shop/state", timeout=5)
        except httpx.TransportError:
            return False
        return answer.status_code == 200 and answer.json()["title"] == "from the recipe"


@pytest.fixture
def site(tmp_path: Path) -> Iterator[ComposeSite]:
    site = ComposeSite(tmp_path)
    try:
        yield site
        print(site.compose("logs"))
    finally:
        site.compose("down", "--timeout", "1")


def test_the_compose_example_serves_and_follows_the_credential(site: ComposeSite) -> None:
    site.compose("up", "--detach")
    until(site.serves, ENTRY)
    site.credential("second\n")
    until(lambda: not site.serves(), ENTRY)
    until(site.serves, ENTRY)
