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
"""The images and the manifests of the gpkube trial, on a kind cluster (kajenn#198).

Each test writes the desired state as a revision in Git gives it to Flux: the
digests of the images and the replicas, on top of ``runtime``. The images come
from a registry, by digest: the digests are those of the files that the trial
promotes. The variables are ``KAJENN_KIND_CONTEXT``, ``KAJENN_TRIAL_REGISTRY``
and ``KAJENN_TRIAL_DIGESTS``, a JSON file with the digests of S1, W1 and W2.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.kubernetes.test_kubernetes import CONTEXT, RETURN, SECRET_UPDATE, Namespace, until

DIGESTS_FILE = os.environ.get("KAJENN_TRIAL_DIGESTS")

pytestmark = pytest.mark.skipif(not (CONTEXT and DIGESTS_FILE), reason="no trial images are given")

RUNTIME = Path(__file__).parent / "runtime"


class Trial(Namespace):
    """The server and the application of the trial, at the revision last applied."""

    def __init__(self, folder: Path) -> None:
        super().__init__()
        self.folder = folder
        self.registry = os.environ["KAJENN_TRIAL_REGISTRY"]
        self.digests: dict[str, str] = json.loads(Path(str(DIGESTS_FILE)).read_text())
        shutil.copytree(RUNTIME, folder / "runtime")
        (folder / "revision").mkdir()

    def revision(self, *, server: int = 1, worker: int = 1, image: str = "W1",
                 restarted: str | None = None) -> None:
        """Apply a desired state; ``restarted`` is a mark on the pod of the server."""
        state: dict[str, Any] = {
            "apiVersion": "kustomize.config.k8s.io/v1beta1", "kind": "Kustomization",
            "namespace": self.name, "resources": ["../runtime"],
            "images": [
                {"name": name, "newName": f"{self.registry}/{name}", "digest": self.digests[key]}
                for name, key in (("kajenn-trial-server", "S1"), ("kajenn-trial-application", image))],
            "replicas": [{"name": "server", "count": server}, {"name": "shop", "count": worker}]}
        if restarted is not None:
            state["patches"] = [{"target": {"kind": "Deployment", "name": "server"}, "patch": json.dumps(
                [{"op": "add", "path": "/spec/template/metadata/annotations",
                  "value": {"trial/restarted": restarted}}])}]
        (self.folder / "revision" / "kustomization.yaml").write_text(json.dumps(state))
        self.kubectl("apply", "--kustomize", str(self.folder / "revision"))
        for name, count in (("server", server), ("shop", worker)):
            if count:  # Kubernetes creates the pod after it answers.
                until(lambda name=name: self.containers(name), 60)

    def containers(self, name: str) -> list[dict[str, Any]]:
        """The containers of the pods of ``name``, as Kubernetes reports them."""
        pods = json.loads(self.kubectl("get", "pods", "--selector", f"app={name}",
                                       "--output", "json"))["items"]
        return [state for pod in pods for state in pod["status"].get("containerStatuses", [])]

    def identity(self, name: str) -> tuple[str, int]:
        """The container of ``name`` that runs, and its restarts."""
        (container,) = self.containers(name)
        return container["containerID"], container["restartCount"]

    def server_ready(self) -> bool:
        return [container["ready"] for container in self.containers("server")] == [True]

    def status(self, path: str) -> int | None:
        """The HTTP status of ``path``, ``None`` when nobody answers."""
        try:
            return httpx.get(f"{self.url}{path}", timeout=5).status_code
        except httpx.TransportError:
            return None

    def answers(self, version: str) -> None:
        """Five answers in a row from the pod of the application, with ``version``."""
        self.served(RETURN)
        expected = {"title": "gpkube trial", "host": self.pod()["metadata"]["name"],
                    "version": version}
        assert [self.state() for _ in range(5)] == [expected] * 5

    def usage(self, name: str) -> str:
        """The memory and the CPU that the container of ``name`` used."""
        peak, cpu = self.kubectl("exec", f"deployment/{name}", "--", "sh", "-c",
                                 "cat /sys/fs/cgroup/memory.peak; head -1 /sys/fs/cgroup/cpu.stat"
                                 ).splitlines()
        return f"{name}: memory peak {int(peak) / 2 ** 20:.0f} MiB, {cpu}"


@pytest.fixture
def trial(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Trial]:
    failed = request.session.testsfailed
    trial = Trial(tmp_path)
    try:
        yield trial
        if request.session.testsfailed > failed:
            trial.report()
    finally:
        trial.close()


def test_the_server_starts_before_the_application(trial: Trial) -> None:
    trial.revision(worker=0)
    # Without the server the proxy of Kubernetes answers 503 too.
    until(lambda: trial.status("/readyz") == 200, RETURN)
    assert trial.status("/shop/state") == 503
    server = trial.identity("server")

    trial.revision()
    trial.answers("1")
    assert trial.identity("server") == server

    # The nodes run the images of the files, and the server does not have the application.
    for name, key in (("server", "S1"), ("shop", "W1")):
        (container,) = trial.containers(name)
        assert container["imageID"].endswith(trial.digests[key])
    found = trial.kubectl("exec", "deployment/server", "--", "python", "-c",
                          "import importlib.util; print(importlib.util.find_spec('shop'))")
    assert found.strip() == "None"
    print(trial.usage("server"), trial.usage("shop"), sep="\n")


def test_the_application_starts_before_the_server(trial: Trial) -> None:
    trial.revision(server=0)
    until(trial.running, RETURN)
    time.sleep(60)
    assert trial.restarts() == 0 and not trial.container()["ready"]
    trial.revision()
    trial.answers("1")
    assert trial.restarts() == 0


def test_the_server_is_replaced(trial: Trial) -> None:
    trial.revision()
    trial.answers("1")
    server, shop = trial.identity("server"), trial.identity("shop")
    trial.revision(restarted="once")
    until(lambda: trial.server_ready() and trial.identity("server") != server, RETURN)
    until(lambda: trial.identity("shop") != shop, RETURN)
    trial.answers("1")


def test_the_credential_changes(trial: Trial) -> None:
    trial.revision()
    trial.answers("1")
    server, shop = trial.identity("server"), trial.identity("shop")
    changed = time.monotonic()
    trial.credential("second")
    until(lambda: trial.identity("shop") != shop, SECRET_UPDATE + RETURN)
    trial.answers("1")
    print(f"served with the new credential after {time.monotonic() - changed:.0f} seconds")
    assert trial.identity("server") == server


def test_the_application_is_updated_and_goes_back(trial: Trial) -> None:
    trial.revision()
    trial.answers("1")
    server = trial.identity("server")
    for image, version in (("W2", "2"), ("W1", "1")):
        applied = time.monotonic()
        trial.revision(image=image)
        until(lambda version=version: (trial.state() or {}).get("version") == version, RETURN)
        print(f"{image} answers after {time.monotonic() - applied:.0f} seconds")
        trial.answers(version)
    assert trial.identity("server") == server
