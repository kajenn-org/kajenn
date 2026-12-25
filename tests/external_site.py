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

"""A site whose applications can run in their own process.

The process of a remote application does not execute ``config.py``: it imports
the class of its application by name. ``write_site`` writes the two files that
such a site has: the module of the applications and, beside it, the recipe.
"""

from __future__ import annotations

import sys
from pathlib import Path
from uuid import uuid4

RECIPE_START = "class Recipe("
TEMPLATES = "from kajenn.config.templates import CONFIGURATION_TEMPLATES\n"


def write_site(config: Path, text: str) -> None:
    """Write ``text`` as a site: what precedes ``class Recipe`` goes into a module of its own.

    The folder becomes importable, as ``kajenn serve`` does with the folder of
    its ``config.py``. The module has a new name each time: Python keeps the
    modules it imported, and the tests share one interpreter.
    """
    applications, start, recipe = text.replace(TEMPLATES, "").partition(RECIPE_START)
    name = f"site_{uuid4().hex}"
    (config.parent / f"{name}.py").write_text(applications)
    config.write_text(f"{TEMPLATES}from {name} import *  # noqa: F403\n\n\n{start}{recipe}")
    sys.path.insert(0, str(config.parent))
