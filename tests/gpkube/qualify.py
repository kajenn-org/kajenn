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
"""Choose the versions of the trial images, and check the images against them (kajenn#198).

    qualify.py select <folder of the wheel> <selection.json> <constraints.txt>
    qualify.py check <selection.json> <digests.json> <folder of S1.tar, W1.tar, W2.tar>

``select`` runs before the build. It reads the latest stable Python and pip from
their official registries and lets pip resolve the dependencies one time. It
fails when a dependency is not at its latest stable release, and when a registry
does not answer. ``check`` runs after the build. It fails when an image has
another version than the selected one.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

PLATFORM = "linux/amd64"
PYTHON_RELEASES = ("https://www.python.org/api/v2/downloads/release/"
                   "?is_published=true&pre_release=false&version=3")
#: The requirement of the server image that the application image does not have.
SERVER_ONLY = "kajenn-db"
USERS = {"S1": "10001", "W1": "10002", "W2": "10002"}
REPOSITORIES = {"S1": "kajenn-trial-server", "W1": "kajenn-trial-application",
                "W2": "kajenn-trial-application"}

INVENTORY = """
import json, os, sys
from importlib.metadata import distributions
from kajenn.kbus_service import PROTOCOL
print(json.dumps({"python": sys.version.split()[0], "user": str(os.getuid()), "protocol": PROTOCOL,
                  "packages": {d.metadata["Name"]: d.version for d in distributions()}}))
"""


def run(*words: str) -> str:
    done = subprocess.run(words, capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(f"{' '.join(words[:4])} …: {done.stderr}")
    return done.stdout


def fetch(url: str) -> Any:
    answer = httpx.get(url, timeout=30, follow_redirects=True)
    answer.raise_for_status()
    return answer.json()


def normal(packages: dict[str, str]) -> dict[str, str]:
    """``packages`` with the names as PyPI writes them in its addresses."""
    return {re.sub(r"[-_.]+", "-", name).lower(): version for name, version in packages.items()}


def latest_python() -> str:
    versions = [re.fullmatch(r"Python (3)\.(\d+)\.(\d+)", release["name"])
                for release in fetch(PYTHON_RELEASES)]
    return ".".join(map(str, max(tuple(map(int, found.groups())) for found in versions if found)))


def latest_release(package: str) -> str:
    version: str = fetch(f"https://pypi.org/pypi/{package}/json")["info"]["version"]
    return version


def base_image(tag: str) -> dict[str, str]:
    """The digests of the official image ``tag``: the index, and the manifest of ``PLATFORM``."""
    raw = run("docker", "buildx", "imagetools", "inspect", "--raw", tag)
    system, architecture = PLATFORM.split("/")
    (manifest,) = [entry["digest"] for entry in json.loads(raw)["manifests"]
                   if (entry["platform"]["os"], entry["platform"]["architecture"])
                   == (system, architecture)]
    return {"tag": tag, "index": f"sha256:{hashlib.sha256(raw.encode()).hexdigest()}",
            "manifest": manifest, "reference": f"{tag}@{manifest}"}


def resolved(wheels: Path, base: str, pip: str, *more: str) -> dict[str, str]:
    """What pip installs in ``base`` for the wheel in ``wheels`` and for ``more``."""
    (wheel,) = wheels.glob("*.whl")
    command = (f"python -m pip install --quiet --root-user-action=ignore pip=={pip} >&2 && "
               "python -m pip install --quiet --root-user-action=ignore --dry-run "
               f"--ignore-installed --report - '/wheels/{wheel.name}' {' '.join(more)}")
    report = json.loads(run("docker", "run", "--rm", "--platform", PLATFORM, "--volume",
                            f"{wheels.resolve()}:/wheels:ro", base, "sh", "-c", command))
    return normal({item["metadata"]["name"]: item["metadata"]["version"]
                   for item in report["install"]})


def select(wheels: Path) -> dict[str, Any]:
    python, pip = latest_python(), latest_release("pip")
    base = base_image(f"python:{python}-slim")
    packages = resolved(wheels, base["reference"], pip, SERVER_ONLY)
    application = resolved(wheels, base["reference"], pip)
    if not application.items() <= packages.items():
        raise SystemExit(f"the two images need different versions: {application}, {packages}")
    # The kajenn of the trial comes from a commit, not from PyPI.
    behind = {name: f"{version}, the latest is {latest}" for name, version in packages.items()
              if name != "kajenn" and (latest := latest_release(name)) != version}
    if behind:
        raise SystemExit(f"not at the latest stable release: {behind}")
    return {"time": datetime.now(UTC).isoformat(timespec="seconds"), "platform": PLATFORM,
            "sources": ["www.python.org", "hub.docker.com", "pypi.org"], "python": python,
            "pip": pip, "base": base, "packages": packages, "application": sorted(application)}


def differences(selection: dict[str, Any], images: dict[str, dict[str, Any]]) -> list[str]:
    """What in ``images`` is not what ``selection`` says; empty when they are qualified."""
    found = []
    for key, image in images.items():
        names = selection["packages"] if key == "S1" else selection["application"]
        expected = {name: selection["packages"][name] for name in names} | {"pip": selection["pip"]}
        for name, value in (("python", selection["python"]), ("platform", selection["platform"]),
                            ("user", USERS[key])):
            if image[name] != value:
                found.append(f"{key}: {name} is {image[name]}, not {value}")
        packages = image["packages"]
        for name in sorted(expected.keys() | packages.keys()):
            if packages.get(name) != expected.get(name):
                found.append(f"{key}: {name} is {packages.get(name)}, not {expected.get(name)}")
    if len({image["protocol"] for image in images.values()}) != 1:
        found.append("the images speak different protocols")
    first, second = images["W1"], images["W2"]
    if first["layers"] != second["layers"]:
        found.append("W1 and W2 have different layers")
    changed = set(first["environment"]) ^ set(second["environment"])
    if changed != {"SHOP_VERSION=1", "SHOP_VERSION=2"}:
        found.append(f"W1 and W2 differ in {sorted(changed)}")
    return found


def archived(archive: Path, digest: str) -> dict[str, Any]:
    """What the OCI file ``archive`` says of its image; its only manifest must be ``digest``."""
    with tarfile.open(archive) as content:
        def read(name: str) -> bytes:
            member = content.extractfile(name)
            assert member is not None
            return member.read()

        def blob(name: str) -> Any:
            data = read(f"blobs/{name.replace(':', '/')}")
            if f"sha256:{hashlib.sha256(data).hexdigest()}" != name:
                raise SystemExit(f"{archive.name}: the content of {name} is another one")
            return json.loads(data)

        found = [entry["digest"] for entry in json.loads(read("index.json"))["manifests"]]
        if found != [digest]:
            raise SystemExit(f"{archive.name} holds {found}, not {digest}")
        manifest = blob(digest)
        configuration = blob(manifest["config"]["digest"])
    settings = configuration["config"]
    return {"digest": digest, "layers": [layer["digest"] for layer in manifest["layers"]],
            "platform": f"{configuration['os']}/{configuration['architecture']}",
            "environment": settings["Env"], "entrypoint": settings["Entrypoint"],
            "command": settings.get("Cmd"), "labels": settings.get("Labels")}


def check(selection: dict[str, Any], digests: dict[str, str], folder: Path) -> dict[str, Any]:
    images = {}
    for key, digest in digests.items():
        # By digest from the registry: the image that the cluster runs.
        reference = f"{os.environ['KAJENN_TRIAL_REGISTRY']}/{REPOSITORIES[key]}@{digest}"
        python = ("docker", "run", "--rm", "--entrypoint", "python", reference)
        run(*python, "-m", "pip", "check")
        inventory = json.loads(run(*python, "-c", INVENTORY))
        inventory["packages"] = normal(inventory["packages"])
        images[key] = {**archived(folder / f"{key}.tar", digest), **inventory}
    return images


def main(command: str, *words: str) -> None:
    paths = [Path(word) for word in words]
    if command == "select":
        wheels, selection_file, constraints = paths
        selection = select(wheels)
        selection_file.write_text(json.dumps(selection, indent=2))
        constraints.write_text("".join(f"{name}=={version}\n" for name, version
                                       in selection["packages"].items() if name != "kajenn"))
        return
    selection_file, digests_file, folder = paths
    selection = json.loads(selection_file.read_text())
    images = check(selection, json.loads(digests_file.read_text()), folder)
    (folder / "inventory.json").write_text(json.dumps(images, indent=2))
    if found := differences(selection, images):
        raise SystemExit("the images are not qualified:\n" + "\n".join(found))


if __name__ == "__main__":
    main(*sys.argv[1:])
