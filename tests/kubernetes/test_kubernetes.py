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
"""An application whose container Kubernetes starts and restarts (kajenn#198).

The tests apply ``server.yaml`` and ``application.yaml`` as they are, each test
in a namespace of its own. The times are the real ones. The tests run only on
the kind cluster that ``KAJENN_KIND_CONTEXT`` names, and never on the current
context of ``kubectl``.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import trustme

CONTEXT = os.environ.get("KAJENN_KIND_CONTEXT")

pytestmark = pytest.mark.skipif(not CONTEXT, reason="no kind cluster is given")

FOLDER = Path(__file__).parent

#: Seconds the application can take to come back after its container is
#: replaced: 30 to find the defect, 30 of terminationGracePeriodSeconds, and
#: the longest pause between two attempts to enter.
RETURN = 120

#: Seconds Kubernetes can take to write a changed Secret in a running container.
SECRET_UPDATE = 150


def run(*words: str, text: str | None = None) -> str:
    done = subprocess.run(words, input=text, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout


def until(condition: Callable[[], Any], seconds: float) -> None:
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, f"not true after {seconds} seconds"
        time.sleep(0.5)


class Namespace:
    """The server and its application, in a namespace of their own."""

    def __init__(self) -> None:
        self.name = f"kajenn-{uuid.uuid4().hex[:8]}"
        run("kubectl", "--context", str(CONTEXT), "create", "namespace", self.name)
        self.proxy = subprocess.Popen(
            ["kubectl", "--context", str(CONTEXT), "proxy", "--port=0"],
            stdout=subprocess.PIPE, text=True)
        assert self.proxy.stdout is not None
        address = re.search(r"127\.0\.0\.1:\d+", self.proxy.stdout.readline())
        assert address is not None
        self.url = (f"http://{address[0]}/api/v1/namespaces/{self.name}"
                    "/services/server:http/proxy")
        authority = trustme.CA()
        certificate = authority.issue_cert("server")
        self.keep("ConfigMap", "kbus-authority", {"ca.pem": authority.cert_pem.bytes().decode()})
        self.keep("Secret", "server-certificate", {
            "tls.crt": "".join(pem.bytes().decode() for pem in certificate.cert_chain_pems),
            "tls.key": certificate.private_key_pem.bytes().decode()})
        self.credential("first")

    def kubectl(self, *words: str, text: str | None = None) -> str:
        return run("kubectl", "--context", str(CONTEXT), "--namespace", self.name, *words,
                   text=text)

    def keep(self, kind: str, name: str, content: dict[str, str]) -> None:
        """Create or replace a ConfigMap or a Secret."""
        if kind == "Secret":
            content = {key: base64.b64encode(value.encode()).decode()
                       for key, value in content.items()}
        self.kubectl("apply", "--filename", "-", text=json.dumps({
            "apiVersion": "v1", "kind": kind, "metadata": {"name": name}, "data": content}))

    def credential(self, value: str) -> None:
        self.keep("Secret", "shop-credential", {"credential": value})

    def start_server(self, app_class: str = "Shop") -> None:
        recipe = (FOLDER / "config.py").read_text().replace("shop:Shop", f"shop:{app_class}")
        self.keep("ConfigMap", "server-recipe", {"config.py": recipe})
        self.kubectl("apply", "--filename", str(FOLDER / "server.yaml"))

    def start_application(self) -> None:
        self.kubectl("apply", "--filename", str(FOLDER / "application.yaml"))
        # Kubernetes creates the pod after it answers.
        until(lambda: self.kubectl("get", "pods", "--selector", "app=shop", "--output", "name"), 30)

    def pod(self) -> dict[str, Any]:
        """The newest pod of the application."""
        pods = json.loads(self.kubectl("get", "pods", "--selector", "app=shop",
                                       "--sort-by", ".metadata.creationTimestamp",
                                       "--output", "json"))["items"]
        newest: dict[str, Any] = pods[-1]
        return newest

    def container(self) -> dict[str, Any]:
        """The state of the application container, empty before Kubernetes creates it."""
        states = self.pod()["status"].get("containerStatuses", [{}])
        container: dict[str, Any] = states[0]
        return container

    def running(self) -> bool:
        return "running" in self.container().get("state", {})

    def restarts(self) -> int:
        return int(self.container().get("restartCount", 0))

    def state(self) -> dict[str, Any] | None:
        """What the application answers, ``None`` while it does not serve."""
        try:
            answer = httpx.get(f"{self.url}/shop/state", timeout=5)
        except httpx.TransportError:
            return None
        if answer.status_code != 200:
            return None
        state: dict[str, Any] = answer.json()
        return state

    def served(self, seconds: float) -> None:
        """Wait until the newest pod answers, and Kubernetes says that it is ready."""
        until(lambda: (self.state() or {}).get("host") == self.pod()["metadata"]["name"], seconds)
        until(lambda: self.container()["ready"], 30)

    def replaced(self, container: str, since: float) -> float:
        """Wait until another container serves; the seconds it took."""
        until(lambda: self.container().get("containerID", container) != container, RETURN)
        self.served(RETURN)
        return time.monotonic() - since

    def report(self) -> None:
        """Print what helps to understand a failure."""
        for words in (["get", "pods", "--output", "wide"], ["get", "events"],
                      ["logs", "deployment/server"], ["logs", "deployment/shop"],
                      ["logs", "deployment/shop", "--previous"]):
            done = subprocess.run(
                ["kubectl", "--context", str(CONTEXT), "--namespace", self.name, *words],
                capture_output=True, text=True)
            print(f"── {' '.join(words)}\n{done.stdout}{done.stderr}")

    def close(self) -> None:
        self.proxy.terminate()
        self.proxy.wait()
        run("kubectl", "--context", str(CONTEXT), "delete", "namespace", self.name, "--wait=false")


@pytest.fixture
def site(request: pytest.FixtureRequest) -> Iterator[Namespace]:
    failed = request.session.testsfailed
    site = Namespace()
    try:
        yield site
        if request.session.testsfailed > failed:
            site.report()
    finally:
        site.close()


@pytest.fixture
def serving(site: Namespace) -> Namespace:
    """A site whose application serves."""
    site.start_server()
    site.start_application()
    site.served(RETURN)
    return site


def test_an_application_waits_for_its_server_without_a_restart(site: Namespace) -> None:
    site.start_application()
    until(site.running, 60)
    time.sleep(320)  # more than the 300 seconds that the construction can take
    assert site.restarts() == 0
    assert not site.container()["ready"]
    site.start_server()
    site.served(RETURN)
    assert site.restarts() == 0


def test_a_slow_application_is_not_restarted(site: Namespace) -> None:
    site.start_server("SlowShop")
    site.start_application()
    until(site.running, 60)
    started = time.monotonic()
    site.served(90 + RETURN)
    assert time.monotonic() - started > 60
    assert site.restarts() == 0


def test_an_application_that_never_starts_is_restarted(site: Namespace) -> None:
    site.start_server("EndlessShop")
    site.start_application()
    until(site.running, 60)
    started = time.monotonic()
    until(lambda: site.restarts() > 0, 420)
    elapsed = time.monotonic() - started
    print(f"restarted after {elapsed:.0f} seconds")
    assert elapsed > 300


def test_a_blocked_event_loop_is_replaced(serving: Namespace) -> None:
    container = serving.container()["containerID"]
    blocked = time.monotonic()
    with pytest.raises(httpx.TimeoutException):
        httpx.get(f"{serving.url}/shop/block", timeout=2)
    elapsed = serving.replaced(container, blocked)
    print(f"served again after {elapsed:.0f} seconds")
    assert elapsed > 30  # the blocked process does not end at SIGTERM


def test_a_frozen_process_is_replaced(serving: Namespace) -> None:
    container = serving.container()["containerID"]
    node = serving.pod()["spec"]["nodeName"]
    process = run("docker", "exec", node, "crictl", "inspect", "--output", "go-template",
                  "--template", "{{.info.pid}}", container.removeprefix("containerd://")).strip()
    frozen = time.monotonic()
    run("docker", "exec", node, "sh", "-c", f"kill -STOP {process}")
    elapsed = serving.replaced(container, frozen)
    print(f"served again after {elapsed:.0f} seconds")
    assert elapsed > 30


def test_a_new_image_takes_the_place_of_the_old_one(serving: Namespace) -> None:
    state = serving.state()
    assert state is not None and state["version"] == "1"
    serving.kubectl("set", "image", "deployment/shop", "shop=kajenn-trial-application:2")
    until(lambda: (serving.state() or {}).get("version") == "2", RETURN)


def test_a_new_credential_reaches_both_sides(serving: Namespace) -> None:
    def server_reads(value: str) -> bool:
        return serving.kubectl("exec", "deployment/server", "--", "cat", "/secrets/shop") == value

    first = serving.pod()["metadata"]["name"]
    serving.credential("second")
    serving.kubectl("delete", "pod", first, "--wait=false")
    until(lambda: server_reads("second"), SECRET_UPDATE)
    serving.served(RETURN)
    assert serving.pod()["metadata"]["name"] != first

    # Without a restart asked by anybody: the server expels, Kubernetes starts again.
    container = serving.container()["containerID"]
    serving.credential("third")
    until(lambda: server_reads("third"), SECRET_UPDATE)
    serving.replaced(container, time.monotonic())
