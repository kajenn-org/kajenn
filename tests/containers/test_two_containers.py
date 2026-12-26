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
"""A remote application in a container of its own, with an image of its own (kajenn#198).

The server container has the recipe and not the package of the applications. The
application container has the package and no configuration. The test starts both
with Docker alone. It runs only when ``KAJENN_SERVER_IMAGE`` and
``KAJENN_APPLICATION_IMAGE`` name the two images.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import trustme
from websockets.sync.client import connect

from kajenn.wsx import WsxEnvelope

SERVER_IMAGE = os.environ.get("KAJENN_SERVER_IMAGE")
APPLICATION_IMAGE = os.environ.get("KAJENN_APPLICATION_IMAGE")

pytestmark = pytest.mark.skipif(
    not (SERVER_IMAGE and APPLICATION_IMAGE), reason="the two container images are not given")

OTHER_PROTOCOL = ("import kajenn.kbus_service as service; service.PROTOCOL = 99; "
                  "from kajenn.remote.__main__ import main; main()")


def docker(*words: str) -> str:
    done = subprocess.run(["docker", *words], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def until(condition: Callable[[], Any], seconds: float = 30) -> Any:
    deadline = time.monotonic() + seconds
    while True:
        value = condition()
        if value:
            return value
        assert time.monotonic() < deadline, "the condition never became true"
        time.sleep(0.1)


class Site:
    """The containers of one test, on a network of their own."""

    #: The folder of the recipe, mounted in the server container.
    recipe = "server"

    def __init__(self, folder: Path) -> None:
        self.name = f"kajenn-{uuid4().hex[:8]}"
        self.folder = folder
        self.exchange = folder / "exchange"
        self.certs = folder / "certs"
        self.containers: list[str] = []
        for shared in (self.exchange, self.certs):
            shared.mkdir()
            shared.chmod(0o777)
        authority = trustme.CA()
        authority.cert_pem.write_to_path(str(self.certs / "ca.pem"))
        issued = authority.issue_cert("server")
        issued.private_key_pem.write_to_path(str(self.certs / "server.key"))
        for number, part in enumerate(issued.cert_chain_pems):
            part.write_to_path(str(self.certs / "server.pem"), append=number > 0)
        for file in self.certs.iterdir():
            file.chmod(0o644)
        docker("network", "create", self.name)

    def start_server(self) -> None:
        self.server = f"{self.name}-server"
        self.containers.append(self.server)
        recipe = Path(__file__).parent / self.recipe
        docker("run", "--detach", "--name", self.server, "--network", self.name,
               "--network-alias", "server", "--publish", "127.0.0.1::8080",
               "--volume", f"{recipe}:/app:ro", "--volume", f"{self.certs}:/certs:ro",
               "--volume", f"{self.exchange}:/exchange", *self.server_options, str(SERVER_IMAGE))
        self.server_answers()

    @property
    def server_options(self) -> list[str]:
        """The other options of ``docker run`` for the server container."""
        return []

    def server_answers(self) -> None:
        self.address = docker("port", self.server, "8080/tcp").splitlines()[0]
        until(lambda: self.status("/control/imported") == 200)

    def taken(self, code: str) -> dict[str, str]:
        """The start options the server gave for ``code``, taken once."""
        posted = self.exchange / code
        until(posted.exists)
        options: dict[str, str] = json.loads(posted.read_text())
        posted.unlink()
        return options

    def start_application(self, code: str, options: dict[str, str] | None = None,
                          *command: str) -> str:
        """Start a container for ``code``; ``command`` replaces the entry point of the image."""
        options = options or self.taken(code)
        variables = self.folder / f"{code}.env"
        variables.write_text("".join(f"{name}={value}\n" for name, value in options.items()))
        name = f"{self.name}-{code}-{uuid4().hex[:4]}"
        self.containers.append(name)
        entry = ["--entrypoint", command[0]] if command else []
        docker("run", "--detach", "--name", name, "--network", self.name,
               "--env-file", str(variables), "--volume", f"{self.certs / 'ca.pem'}:/certs/ca.pem:ro",
               *entry, str(APPLICATION_IMAGE), *command[1:])
        return name

    def get(self, path: str, **options: Any) -> httpx.Response:
        return httpx.get(f"http://{self.address}{path}", timeout=10, **options)

    def status(self, path: str) -> int | None:
        try:
            return self.get(path).status_code
        except httpx.TransportError:
            return None

    def serves(self) -> None:
        until(lambda: self.status("/store/state") == 200)

    def ended(self, container: str) -> int:
        """The exit code of ``container``, once it ended."""
        until(lambda: docker("inspect", "--format", "{{.State.Running}}", container) == "false")
        return int(docker("inspect", "--format", "{{.State.ExitCode}}", container))

    def log(self, container: str) -> str:
        done = subprocess.run(["docker", "logs", container], capture_output=True, text=True)
        return done.stdout + done.stderr

    def memory(self, container: str) -> float:
        """The resident memory of the first process of ``container``, in MiB."""
        status = docker("exec", container, "cat", "/proc/1/status")
        line = next(line for line in status.splitlines() if line.startswith("VmRSS"))
        return int(line.split()[1]) / 1024

    def close(self) -> None:
        for container in self.containers:
            subprocess.run(["docker", "rm", "--force", container], capture_output=True)
        docker("network", "rm", self.name)


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Site]:
    site = Site(tmp_path)
    try:
        site.start_server()
        yield site
    finally:
        for container in site.containers:
            print(f"── {container}\n{site.log(container)}")
        site.close()


def token(options: dict[str, str]) -> str:
    return options["KAJENN_KBUS_PARENT"].split(":")[2].partition("@")[0]


def test_two_images_make_one_site(site: Site, capsys: pytest.CaptureFixture[str]) -> None:
    options = site.taken("shop")
    assert set(options) == {"KAJENN_KBUS_PARENT", "KAJENN_KBUS_OPTIONS"}
    container = site.start_application("shop", options)
    site.serves()
    assert site.get("/control/imported").text == "no"
    state = site.get("/store/state").json()
    assert state["title"] == "from the recipe"
    assert state["python"] == [3, 15]
    assert state["home"] == "/home/shop"
    assert not {name for name in state["environment"] if name.startswith("KAJENN")}
    with connect(f"ws://{site.address}/store/echo") as socket:
        socket.send("hello")
        assert socket.recv(timeout=10) == "hello"
    server, application = site.memory(site.server), site.memory(container)
    with capsys.disabled():
        print(f"\nresident memory: server {server:.1f} MiB, application {application:.1f} MiB")
    assert application < server


def test_a_page_receives_a_message(site: Site) -> None:
    site.start_application("pages")
    until(lambda: site.status("/pages/tab") == 200)
    with httpx.Client(base_url=f"http://{site.address}", timeout=10) as browser:
        page = browser.get("/pages/tab").text
        cookie = f"session_id={browser.cookies['session_id']}"
        with connect(f"ws://{site.address}/pages/_wsx",
                     additional_headers={"cookie": cookie}) as socket:
            socket.send(WsxEnvelope(id="1", method="WSK", path="/pages/_wsx/openchannel",
                                    page_id=page).encode())
            assert WsxEnvelope(socket.recv(timeout=10)).status == 200
            assert browser.get("/pages/notify", params={"pid": page}).text == "True"
            event = WsxEnvelope(socket.recv(timeout=10))
    assert (event.path, event.page_id, event.data) == ("changed", page, {"draft": "saved"})


def test_another_protocol_is_refused(site: Site) -> None:
    options = site.taken("shop")
    refused = site.start_application("shop", options, "python", "-P", "-c", OTHER_PROTOCOL)
    assert site.ended(refused) != 0
    assert site.status("/store/state") == 503
    assert "protocol 99" in site.log(site.server)
    for container in (site.server, refused):
        assert token(options) not in site.log(container)
    # The same credential admits the process that speaks the protocol of the server.
    site.start_application("shop", options)
    site.serves()


def test_each_container_restarts(site: Site) -> None:
    first = site.start_application("shop")
    site.serves()
    docker("kill", first)
    second = site.start_application("shop")
    site.serves()
    docker("restart", site.server)
    site.ended(second)
    site.server_answers()
    third = site.start_application("shop")
    site.serves()
    docker("kill", third)
    docker("restart", site.server)
    site.server_answers()
    # The server that ended can have asked for a process before it ended: only
    # the options of the one that runs now admit.
    until(lambda: site.exchange.joinpath("pages").exists())
    site.start_application("shop")
    site.serves()


def test_a_removed_application_does_not_come_back(site: Site) -> None:
    container = site.start_application("shop")
    site.serves()
    assert site.status("/control/remove?code=shop") == 200
    assert site.status("/store/state") == 404
    docker("restart", container)
    assert site.ended(container) != 0
    assert site.status("/store/state") == 404
    assert not (site.exchange / "shop").exists()
