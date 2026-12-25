# Copyright 2026 Softwell S.r.l.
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
"""The credential of an application whose process a platform starts.

``WorkerCredential`` reads it again and again from the live configuration of the
server, and says which text admits the process now. Its log names the
application and what happened, never the text, a path or a variable.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

__all__ = ["WorkerCredential"]


class WorkerCredential:
    """The credential that admits the process of one application, followed over time.

    ``read`` gives the value written in the recipe, with its resolver called.
    The value can be used when it is a text that is not blank: the spaces and
    the line ends around it do not count.

    A value that cannot be used keeps the previous credential for
    ``MISSING_LIMIT`` seconds: a platform that rewrites a file can leave it out
    for a moment. After that time no process enters until a usable value is back.
    """

    #: Seconds between two readings.
    CHECK_INTERVAL = 10.0

    #: Seconds without a usable value, one reading after the other, before the
    #: credential admits no process.
    MISSING_LIMIT = 60.0

    def __init__(self, code: str, read: Callable[[], Any]) -> None:
        self.code = code
        self._read = read
        self._current: str | None = None
        self._unusable_since: float | None = None
        self._logger = logging.getLogger(__name__)

    @property
    def current(self) -> str | None:
        """The credential that admits now; ``None`` when no process may enter."""
        return self._current

    def refresh(self) -> str | None:
        """Read the value again and update ``current``.

        Returns:
            Why a process that entered before must leave: ``credential_changed``
            or ``credential_missing``. ``None`` when it can stay.
        """
        value = self._usable_value()
        now = time.monotonic()
        if value is not None:
            if self._unusable_since is not None:
                self._logger.info("application %r: its worker credential is back", self.code)
            self._unusable_since = None
            previous, self._current = self._current, value
            return "credential_changed" if previous not in (None, value) else None
        if self._unusable_since is None:
            self._unusable_since = now
        elif self._current is not None and now - self._unusable_since >= self.MISSING_LIMIT:
            self._logger.error("application %r: no worker credential for %g seconds: its process "
                               "is disconnected and no process enters", self.code,
                               self.MISSING_LIMIT)
            self._current = None
            return "credential_missing"
        return None

    def _usable_value(self) -> str | None:
        """The value of the recipe without the spaces around it, or ``None``.

        Any error of the resolver counts as no value. The log has the type of
        the error alone: its text can hold a path.
        """
        try:
            value = self._read()
        except Exception as failure:
            reason = type(failure).__name__
        else:
            if isinstance(value, str) and value.strip():
                return value.strip()
            reason = "it is empty or not a text"
        if self._unusable_since is None:
            self._logger.warning("application %r: its worker credential cannot be used: %s",
                                 self.code, reason)
        return None
