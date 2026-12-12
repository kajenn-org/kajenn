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

"""The two-step password login of an interactive client, and the browser origin rule.

A login dialog signs in with two requests on the same session:

1. ``POST /_auth/login`` with ``identity``, ``password`` and ``check_only=true``.
   The password is verified with the lockout rule of ``/_auth/login``. A
   refusal answers ``{"error": ...}`` and writes nothing in the session. A
   success attaches **no** avatar: the session keeps a ``PendingLogin`` and
   the answer is ``{"challenge", "groups", "primary_group", "expires_in"}``.
   ``groups`` lists the groups of the user that have a group record.
2. ``POST /_auth/confirm_login`` with ``challenge`` and, when the user has
   more than one group, ``group``. The challenge is consumed once. The user
   record is read again: its status, its ``system`` flag, its password and its
   group list must be those of step 1, and the group must still have a
   record. Only then the avatar is attached and the middleware renews the
   cookie token. The answer is ``{identity, group, tags, groups}``.

``POST /_auth/cancel_login`` with the ``challenge`` deletes the pending login
of that challenge. A cancel with another challenge changes nothing.

One session holds at most one pending login: a new step 1 replaces it. A
pending login lives ``CHALLENGE_SECONDS``. Its proof is kept only as a sha256
hash. The pending login is never written to a session snapshot: ``dump``
keeps no session data.

Group rule of step 2: zero groups give the personal tags only; one group is
selected without a choice; several groups need an explicit ``group``. The
primary group does not select a group in this flow. A missing choice keeps the
pending login, so the dialog can ask again. Any other refusal consumes it.

Browser origin rule (``cross_origin_refusal``): an HTTP request with a method
other than GET, HEAD or OPTIONS, without an ``Authorization`` header, that
does not come through the KajennBus, is refused when ``Sec-Fetch-Site`` is
``cross-site`` or ``same-site``, or when its ``Origin`` is neither the
request's own host nor the origin of the server's ``external_url``. A request
without ``Origin`` and ``Sec-Fetch-Site`` is not a browser request and is not
refused. ``AuthApplicationBase`` applies the rule to every request it
executes.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

__all__ = [
    "CHALLENGE_SECONDS",
    "PENDING_LOGIN_KEY",
    "PendingLogin",
    "cross_origin_refusal",
]

#: Seconds a pending login waits for its confirmation.
CHALLENGE_SECONDS = 180

#: The key of the pending login in ``session.data``.
PENDING_LOGIN_KEY = "_auth_pending_login"

#: Methods that never change state: the origin rule does not apply to them.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

DEFAULT_PORTS = {"http": 80, "https": 443}


def digest(text: str) -> str:
    """The sha256 hex digest of ``text``."""
    return hashlib.sha256(text.encode()).hexdigest()


class PendingLogin:
    """A verified password that waits for its confirmation, kept in one session.

    Note:
        The record lives in ``session.data[PENDING_LOGIN_KEY]`` as a dict:
        ``identity``, ``proof_hash``, ``password_stamp``, ``groups_stamp`` and
        ``expires``.
    """

    def __init__(self, session: Any) -> None:
        """Bind to ``session``."""
        self.session = session

    @property
    def record(self) -> dict[str, Any] | None:
        """The pending record, or None."""
        record: dict[str, Any] | None = self.session.data[PENDING_LOGIN_KEY]
        return record

    @staticmethod
    def password_stamp(user: dict[str, Any]) -> str:
        """A digest that changes when the password of ``user`` changes."""
        return digest(user.get("password_hash") or "")

    @staticmethod
    def groups_stamp(user: dict[str, Any]) -> str:
        """A digest that changes when the group list of ``user`` changes."""
        return digest("\n".join(user.get("groups", [])))

    def start(self, user: dict[str, Any]) -> tuple[str, int]:
        """Replace any pending login with one for ``user``; return the proof and its seconds."""
        proof = secrets.token_urlsafe(32)
        self.session.data[PENDING_LOGIN_KEY] = {
            "identity": user["identity"],
            "proof_hash": digest(proof),
            "password_stamp": self.password_stamp(user),
            "groups_stamp": self.groups_stamp(user),
            "expires": time.time() + CHALLENGE_SECONDS,
        }
        self.session.mark_dirty()
        return proof, CHALLENGE_SECONDS

    def matching(self, challenge: str) -> dict[str, Any] | None:
        """The pending record when ``challenge`` is its proof, else None."""
        record = self.record
        if record is None or not isinstance(challenge, str) or not challenge:
            return None
        if not secrets.compare_digest(record["proof_hash"], digest(challenge)):
            return None
        return record

    def clear(self) -> None:
        """Delete the pending login, if any."""
        if self.session.data.pop(PENDING_LOGIN_KEY, None) is not None:
            self.session.mark_dirty()

    def is_current(self, record: dict[str, Any], user: dict[str, Any]) -> bool:
        """True when ``record`` is not expired and ``user`` is unchanged since step 1."""
        return bool(
            time.time() < record["expires"]
            and record["password_stamp"] == self.password_stamp(user)
            and record["groups_stamp"] == self.groups_stamp(user)
        )


def web_origin(url: str) -> tuple[str, str, int | None]:
    """Scheme, lowercase host and effective port of ``url``.

    Raises:
        ValueError: ``url`` has an invalid port.
    """
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    return scheme, (parts.hostname or "").lower(), parts.port or DEFAULT_PORTS.get(scheme)


def raw_header(scope: Any, name: bytes) -> str | None:
    """The header ``name`` as sent, or None."""
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            decoded: str = value.decode("latin-1")
            return decoded
    return None


def cross_origin_refusal(scope: Any, external_url: str | None, http_channel: str) -> str | None:
    """The reason to refuse a browser request from another origin, or None (module doc)."""
    if scope.get("type") != "http" or scope.get("method", "GET") in SAFE_METHODS:
        return None
    if scope.get("kajenn.kbus") or scope.get("kajenn.channel", http_channel) != http_channel:
        return None
    if raw_header(scope, b"authorization"):
        return None
    fetch_site = raw_header(scope, b"sec-fetch-site")
    if fetch_site in {"cross-site", "same-site"}:
        return f"request from a {fetch_site} page"
    origin = raw_header(scope, b"origin")
    if origin is None:
        return None
    try:
        origin_parts = web_origin(origin)
    except ValueError:
        return "invalid Origin"
    if not origin_parts[1]:
        return "opaque Origin"
    host = raw_header(scope, b"host") or ""
    if host and urlsplit(origin).netloc.lower() == host.lower():
        return None
    if external_url and web_origin(external_url) == origin_parts:
        return None
    return f"request from origin {origin}"
