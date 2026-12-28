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
"""Applications in containers that a platform starts: ``spawner="prepared"`` (kajenn#198).

Docker takes the place of the platform. ``--restart always`` starts a container
again when its process ends. Each side has its own copy of the credential, in a
folder of its own: nothing passes from the server to the application container
but the kbus. The times are the real ones: the server reads a credential every
10 seconds and tolerates 60 seconds without it.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import trustme

from .test_two_containers import (
    APPLICATION_IMAGE,
    OTHER_PROTOCOL,
    SERVER_IMAGE,
    Site,
    docker,
    until,
)

pytestmark = pytest.mark.skipif(
    not (SERVER_IMAGE and APPLICATION_IMAGE), reason="the two container images are not given")

#: Seconds an entry can take: the longest pause between two attempts of a
#: process, and the time Docker waits before it starts a container again.
ENTRY = 90


def write(path: Path, text: str) -> None:
    """Replace the file at once, as a platform does with a secret."""
    waiting = path.with_name(f".{path.name}")
    waiting.write_text(text)
    waiting.chmod(0o644)
    os.replace(waiting, path)


class PreparedSite(Site):
    """A server and the containers of its applications, each with its copy of the secrets."""

    recipe = "prepared"

    def __init__(self, folder: Path) -> None:
        super().__init__(folder)
        #: The name of each container of an application, by the host name inside it.
        self.hosts: dict[str, str] = {}
        self.secrets = folder / "secrets"
        self.secrets.mkdir()
        self.secrets.chmod(0o755)
        for code in ("shop", "other"):
            write(self.secrets / code, f"{code} first\n")

    @property
    def server_options(self) -> list[str]:
        return ["--volume", f"{self.secrets}:/secrets:ro"]

    def worker(self, code: str = "shop", credential: str | None = None, *,
               authority: Path | None = None, command: tuple[str, ...] = ()) -> str:
        """Start a container for ``code``; ``command`` replaces the entry point of the image."""
        name = f"{self.name}-{code}-{len(self.containers)}"
        self.containers.append(name)
        folder = self.folder / name
        folder.mkdir()
        folder.chmod(0o755)
        write(folder / "credential", credential or f"{code} first\n")
        entry = ["--entrypoint", command[0]] if command else []
        docker("run", "--detach", "--name", name, "--network", self.name, "--restart", "always",
               "--publish", "127.0.0.1::8081",
               "--env", f"KAJENN_KBUS_PARENT=wss://{code}@server:9443/kbus",
               "--env", f"KAJENN_KBUS_OPTIONS={json.dumps({'cafile': '/certs/ca.pem'})}",
               "--env", "KAJENN_WORKER_CREDENTIAL_FILE=/secret/credential",
               "--env", "KAJENN_WORKER_PROBE_PORT=8081",
               "--volume", f"{folder}:/secret:ro",
               "--volume", f"{authority or self.certs / 'ca.pem'}:/certs/ca.pem:ro",
               *entry, str(APPLICATION_IMAGE), *command[1:], "--wait")
        self.hosts[docker("inspect", "--format", "{{.Config.Hostname}}", name)] = name
        return name

    def change_worker(self, container: str, credential: str) -> None:
        write(self.folder / container / "credential", credential)

    def host(self, code: str = "shop") -> str | None:
        """The container that answers for ``code``, ``None`` when the mount answers 503."""
        answer = self.get(f"/{code}/state")
        assert answer.status_code in (200, 503)
        if answer.status_code == 503:
            return None
        return self.hosts[answer.json()["host"]]

    def served_by(self, container: str, code: str = "shop") -> None:
        until(lambda: self.host(code) == container, ENTRY)

    def probe(self, container: str, path: str) -> int | None:
        """The status of a probe, ``None`` when nothing answers in 2 seconds.

        Docker publishes no port while it starts a container again.
        """
        published = subprocess.run(["docker", "port", container, "8081/tcp"],
                                   capture_output=True, text=True).stdout.splitlines()
        if not published:
            return None
        try:
            return httpx.get(f"http://{published[0]}{path}", timeout=2).status_code
        except httpx.TransportError:
            return None

    def restarts(self, container: str) -> int:
        return int(docker("inspect", "--format", "{{.RestartCount}}", container))


class Steady:
    """Requests to one application, one after the other, while the test does something else."""

    def __init__(self, site: PreparedSite, path: str) -> None:
        self.answers: list[int | None] = []
        self.ended = threading.Event()
        self.thread = threading.Thread(target=self.run, args=(site, path))

    def run(self, site: PreparedSite, path: str) -> None:
        while not self.ended.wait(0.05):
            self.answers.append(site.status(path))

    def __enter__(self) -> Steady:
        self.thread.start()
        return self

    def __exit__(self, *failure: object) -> None:
        self.ended.set()
        self.thread.join()


@pytest.fixture
def site(tmp_path: Path) -> Iterator[PreparedSite]:
    site = PreparedSite(tmp_path)
    try:
        yield site
    finally:
        for container in site.containers:
            print(f"── {container}\n{site.log(container)}")
        site.close()


def test_the_containers_start_and_restart_in_any_order(site: PreparedSite) -> None:
    first = site.worker()
    until(lambda: "waits for its server" in site.log(first))
    until(lambda: site.probe(first, "/live") == 200)
    assert site.probe(first, "/ready") == 503
    site.start_server()
    site.served_by(first)
    until(lambda: site.probe(first, "/ready") == 200)
    state = site.get("/shop/state").json()
    assert state["title"] == "shop from the recipe"
    assert not {name for name in state["environment"] if name.startswith("KAJENN")}

    docker("restart", site.server)
    site.server_answers()
    site.served_by(first)
    docker("restart", first)
    site.served_by(first)

    second = site.worker()
    until(lambda: "waits for its server" in site.log(second))
    assert site.host() == first
    docker("rm", "--force", first)
    site.served_by(second)


def test_a_frozen_container_leaves_its_place_and_does_not_take_it_back(site: PreparedSite) -> None:
    site.start_server()
    frozen = site.worker()
    site.served_by(frozen)
    assert site.probe(frozen, "/live") == 200
    address = docker("port", frozen, "8081/tcp").splitlines()[0]
    docker("pause", frozen)
    try:
        with pytest.raises(httpx.TimeoutException):
            httpx.get(f"http://{address}/live", timeout=2)
        assert site.status("/control/forget") == 200
        replacement = site.worker()
        site.served_by(replacement)
    finally:
        docker("unpause", frozen)
    until(lambda: site.restarts(frozen) > 0, ENTRY)
    until(lambda: site.probe(frozen, "/live") == 200)
    assert site.probe(frozen, "/ready") == 503
    assert site.host() == replacement


def test_who_is_not_recognised_receives_no_configuration(
        site: PreparedSite, tmp_path: Path) -> None:
    site.start_server()
    authority = tmp_path / "another-ca.pem"
    trustme.CA().cert_pem.write_to_path(str(authority))
    authority.chmod(0o644)
    refused = {
        site.worker(authority=authority): "CERTIFICATE_VERIFY_FAILED",
        site.worker(credential="another credential\n"): "wrong secret",
        site.worker(command=("python", "-P", "-c", OTHER_PROTOCOL)): "protocol"}
    for container, reason in refused.items():
        until(lambda container=container, reason=reason: reason in site.log(container))
        assert "shop imported" not in site.log(container)
    assert "protocol 99" in site.log(site.server)
    assert site.host() is None
    for container in (site.server, *refused):
        for secret in ("shop first", "another credential", "/secrets/shop"):
            assert secret not in site.log(container)
        if container != site.server:
            docker("rm", "--force", container)
    site.served_by(site.worker())


@pytest.mark.parametrize("first_side", ["server", "worker"])
def test_a_new_credential_expels_who_entered_with_the_old_one(
        site: PreparedSite, first_side: str) -> None:
    site.start_server()
    container, other = site.worker(), site.worker("other")
    site.served_by(container)
    site.served_by(other, "other")
    with Steady(site, "/other/state") as steady:
        if first_side == "server":
            write(site.secrets / "shop", "shop second\n")
            until(lambda: site.restarts(container) > 0, ENTRY)
            until(lambda: site.log(container).count("wrong secret") > 0)
            assert site.host() is None
            site.change_worker(container, "shop second\n")
        else:
            site.change_worker(container, "shop second\n")
            time.sleep(12)  # the server reads its own copy in the meantime
            assert site.host() == container
            assert site.restarts(container) == 0
            write(site.secrets / "shop", "shop second\n")
            until(lambda: site.restarts(container) > 0, ENTRY)
        site.served_by(container)
        late = site.worker(credential="shop first\n")
        until(lambda: "wrong secret" in site.log(late))
        assert site.host() == container
    assert len(steady.answers) > 50
    assert set(steady.answers) == {200}


def test_the_credential_of_the_server_can_be_missing_for_a_time(site: PreparedSite) -> None:
    site.start_server()
    container = site.worker()
    site.served_by(container)
    (site.secrets / "shop").unlink()
    time.sleep(25)
    write(site.secrets / "shop", "shop first\n")
    time.sleep(12)  # the server reads it again
    assert site.host() == container

    removed = time.monotonic()
    (site.secrets / "shop").unlink()
    until(lambda: site.host() is None, ENTRY)
    assert time.monotonic() - removed >= 60
    until(lambda: site.restarts(container) > 0)
    write(site.secrets / "shop", "shop first\n")
    site.served_by(container)
