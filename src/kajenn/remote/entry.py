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
"""How the process of a remote application reaches its server.

``ServerEntry`` reads what the environment says about the server and gives one
connection with the configuration that the server answered. Until it has that
answer, the process holds nothing of its application: ``enter`` can try again
as many times as needed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import ssl
import time
from collections.abc import Awaitable, Callable, MutableMapping
from importlib.metadata import version
from pathlib import Path
from typing import Any

import kbus

from ..kbus_service import PROTOCOL, SERVER_MEMBER
from ..spawner import OPTIONS_VARIABLE, PARENT_VARIABLE

__all__ = [
    "ATTEMPT_TIMEOUT", "CREDENTIAL_FILE_VARIABLE", "ConfigurationChanged", "CredentialUnavailable",
    "ServerEntry",
]

#: The environment variable with the path of the file that holds the credential.
CREDENTIAL_FILE_VARIABLE = "KAJENN_WORKER_CREDENTIAL_FILE"

#: Seconds of one attempt of a process that waits, from the connection to the
#: configuration received.
ATTEMPT_TIMEOUT = 10.0

#: The first and the longest pause between two attempts, in seconds. Each pause
#: is twice the previous one. The jitter makes it shorter, down to a half.
FIRST_PAUSE = 1.0
LONGEST_PAUSE = 30.0

#: Seconds that ``enter_again`` can take. It covers a restart of the server.
REENTRY_TIMEOUT = 30.0

#: Seconds after which the log repeats a reason that did not change.
SAME_REASON_INTERVAL = 300.0


Handler = Callable[[kbus.Message, Any], Awaitable[None]]


class CredentialUnavailable(Exception):
    """The file of the credential is not there, cannot be read or holds nothing."""


class ConfigurationChanged(Exception):
    """The server has another configuration than the one the application is built from."""


class ServerEntry:
    """The server of this process, as the environment gives it.

    It takes its variables out of ``environment``. ``KAJENN_KBUS_PARENT`` is
    ``<scheme>://<code>:<credential>@<location>``. With
    ``KAJENN_WORKER_CREDENTIAL_FILE`` the credential comes from that file, read
    at each attempt, and the URL is ``<scheme>://<code>@<location>``.
    ``KAJENN_KBUS_OPTIONS`` is a JSON object with ``limits`` and ``cafile``:
    without it the limits are those of kbus and the certificate of the server is
    verified with the authorities of the system.
    """

    def __init__(self, environment: MutableMapping[str, str]) -> None:
        self.scheme, _, rest = environment.pop(PARENT_VARIABLE).partition("://")
        names, _, self.location = rest.partition("@")
        self.code, _, self._url_credential = names.partition(":")
        self.credential_file = environment.pop(CREDENTIAL_FILE_VARIABLE, None)
        options = json.loads(environment.pop(OPTIONS_VARIABLE, "{}"))
        self.limits = kbus.Limits(**options.get("limits", {}))
        self.cafile: str | None = options.get("cafile")
        self._logger = logging.getLogger(__name__)

    @property
    def credential(self) -> str:
        """The credential to enter with now; ``CredentialUnavailable`` when there is none.

        The text of the error goes in the log: it does not have the path.
        """
        if self.credential_file is None:
            return self._url_credential
        try:
            credential = Path(self.credential_file).read_text().strip()
        except (OSError, UnicodeDecodeError) as failure:
            raise CredentialUnavailable(
                f"the file that {CREDENTIAL_FILE_VARIABLE} names cannot be read: "
                f"{type(failure).__name__}") from None
        if not credential:
            raise CredentialUnavailable(f"the file that {CREDENTIAL_FILE_VARIABLE} names is empty")
        return credential

    async def attempt(self, handler: Handler) -> tuple[kbus.Member, bytes]:
        """Enter once, ask for the configuration, and return the member with the answer.

        An error and a cancellation leave no connection open.
        """
        member = kbus.Member(self.code, secret=self.credential, handler=handler, limits=self.limits)
        context = ssl.create_default_context(cafile=self.cafile) if self.scheme == "wss" else None
        await member.connect(f"{self.scheme}://{self.location}", ssl=context)
        try:
            answer = await member.call(f"{SERVER_MEMBER}.configuration", kbus.Message(
                {"protocol": PROTOCOL, "version": version("kajenn")}))
        except BaseException:
            member.connected.abort()
            raise
        return member, answer.payload

    async def enter(self, handler: Handler) -> tuple[kbus.Member, bytes]:
        """``attempt`` until one succeeds.

        Each attempt has ``ATTEMPT_TIMEOUT`` seconds. The log has the reason of
        a failure when it changes, and every ``SAME_REASON_INTERVAL`` seconds
        while it stays the same.
        """
        pause = FIRST_PAUSE
        logged: tuple[str, float] | None = None
        while True:
            try:
                async with asyncio.timeout(ATTEMPT_TIMEOUT):
                    return await self.attempt(handler)
            except TimeoutError:
                reason = f"no answer in {ATTEMPT_TIMEOUT:g} seconds"
            except (kbus.Error, OSError, CredentialUnavailable) as failure:
                reason = f"{type(failure).__name__}: {failure}"
            now = time.monotonic()
            if logged is None or logged[0] != reason or now - logged[1] >= SAME_REASON_INTERVAL:
                self._logger.warning("application %r waits for its server: %s", self.code, reason)
                logged = reason, now
            await asyncio.sleep(pause * random.uniform(0.5, 1))
            pause = min(pause * 2, LONGEST_PAUSE)

    async def enter_again(self, handler: Handler, configuration: bytes) -> kbus.Member:
        """``enter`` for a process that already built its application from ``configuration``.

        ``ConfigurationChanged`` when the server answers another one, and
        ``TimeoutError`` after ``REENTRY_TIMEOUT`` seconds: a process does not
        wait longer with an application in it.
        """
        async with asyncio.timeout(REENTRY_TIMEOUT):
            member, answered = await self.enter(handler)
        if answered != configuration:
            member.connected.abort()
            raise ConfigurationChanged(
                f"the configuration of {self.code!r} changed while the application started")
        return member
