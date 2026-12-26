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
"""The check of the trial images refuses an image that is not the selected one (kajenn#198)."""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

import pytest

from .qualify import differences

SELECTION = {"python": "3.15.3", "pip": "26.3.1", "platform": "linux/amd64",
             "packages": {"kajenn": "1.0+g1", "kajenn-kbus": "0.2.0", "kajenn-db": "0.12.0"},
             "application": ["kajenn", "kajenn-kbus"]}


def image(user: str, version: str | None = None, **packages: str) -> dict[str, Any]:
    return {"python": "3.15.3", "platform": "linux/amd64", "user": user, "protocol": 1,
            "layers": ["a", "b"], "environment": ["HOME=/"] + (
                [f"SHOP_VERSION={version}"] if version else []),
            "packages": {"pip": "26.3.1", "kajenn": "1.0+g1", "kajenn-kbus": "0.2.0", **packages}}


IMAGES = {"S1": image("10001", **{"kajenn-db": "0.12.0"}), "W1": image("10002", "1"),
          "W2": image("10002", "2")}


def test_the_selected_images_are_qualified() -> None:
    assert differences(SELECTION, IMAGES) == []


@pytest.mark.parametrize(("change", "reason"), [
    (lambda images: images["W2"].update(python="3.12.16"), "W2: python is 3.12.16, not 3.15.3"),
    (lambda images: images["W1"].update(user="0"), "W1: user is 0, not 10002"),
    (lambda images: images["S1"].update(platform="linux/arm64"),
     "S1: platform is linux/arm64, not linux/amd64"),
    (lambda images: images["W2"]["packages"].update(pip="25.0.1"), "W2: pip is 25.0.1, not 26.3.1"),
    (lambda images: images["S1"]["packages"].update(kajenn="1.0"), "S1: kajenn is 1.0, not 1.0+g1"),
    (lambda images: images["S1"]["packages"].pop("kajenn-db"), "S1: kajenn-db is None, not 0.12.0"),
    (lambda images: images["W1"]["packages"].pop("kajenn-kbus"),
     "W1: kajenn-kbus is None, not 0.2.0"),
    (lambda images: images["W2"]["packages"].update({"kajenn-db": "0.12.0"}),
     "W2: kajenn-db is 0.12.0, not None"),
    (lambda images: images["W2"].update(protocol=2), "the images speak different protocols"),
    (lambda images: images["W2"].update(layers=["a", "c"]), "W1 and W2 have different layers"),
    (lambda images: images["W2"]["environment"].append("MORE=1"),
     "W1 and W2 differ in ['MORE=1', 'SHOP_VERSION=1', 'SHOP_VERSION=2']"),
])
def test_another_image_is_refused(change: Callable[[dict[str, Any]], Any], reason: str) -> None:
    images = copy.deepcopy(IMAGES)
    change(images)
    assert reason in differences(SELECTION, images)
