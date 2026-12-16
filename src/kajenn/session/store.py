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

"""Session store — the storage Protocol and the in-memory default.

``SessionStore`` is a runtime-checkable ``Protocol`` (get/get_by_token/create/
renew_token/save/delete/purge_expired/dump/restore/save_snapshot/load_snapshot). A custom backend
either subclasses ``SessionStore`` or implements every method it declares.
``save_snapshot``/``load_snapshot`` carry default bodies that do nothing and
return ``0``: a subclass that persists on its own (a database, Redis) needs no
snapshot and inherits them. Its test suite is a shared CONTRACT suite driven
by a store factory (§5.9), so a custom backend plugs into the SAME tests.
A session has an id and a cookie token, two different ``secrets`` values
(``Session`` module doc). ``get`` and ``delete`` take the id; ``get_by_token``
takes the cookie value; ``renew_token`` gives a session a new token and the old
token stops leading to it.
``MemorySessionStore`` is the dict-backed only shipped store: ``secrets``
ids and tokens, a ``default_ttl`` for new sessions, lazy expiry on ``get``, and a
delta-checked ``purge_expired`` at ``create`` time — the mass reap runs only
when ``PURGE_INTERVAL`` has elapsed since the last one, with no background
task and no purge loop anywhere else.
``dump``/``restore`` persist the token, meta and the keyed avatars' identity
and group only — never the tags, never the data Bag. The serialized shape is
``{id: {token, meta, avatars: {key: {identity, group}}}}``, the avatars being
the whole wardrobe of the session. A
restored avatar has no tags: the server asks the authentication application
for the tags of the root avatar at every request.
``save_snapshot``/``load_snapshot`` are the OTHER persistence pair — one
pickle file carrying every live session whole, data Bag included, the
development survival line ``SessionMixin`` drives around the lifespan.
``create()`` is anonymous by default (``avatar is None``); capturing an identity
into a session is an explicit ``create(avatar=...)``, which dresses the root
slot.
"""

from __future__ import annotations

import pickle
import secrets
import time
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from .avatar import Avatar
from .session import Session

__all__ = ["SessionStore", "MemorySessionStore", "PURGE_INTERVAL"]

PURGE_INTERVAL = 300.0   # seconds between two mass reaps of expired sessions


@runtime_checkable
class SessionStore(Protocol):
    """Protocol for session storage backends."""

    def get(self, session_id: str) -> Session | None:
        """Retrieve a session by id, or ``None`` if unknown or expired."""
        ...

    def get_by_token(self, token: str) -> Session | None:
        """Retrieve a session by its cookie token, or ``None`` if unknown or expired."""
        ...

    def create(self, avatar: Avatar | None = None) -> Session:
        """Create a new session with a unique id and token (anonymous by default).

        ``avatar`` dresses the session's root slot.
        """
        ...

    def renew_token(self, session: Session) -> None:
        """Give ``session`` a new unique token; the old token stops leading to it.

        The id, the avatars and the data do not change. ``SessionMiddleware``
        calls it at the end of a request that changed the root identity or
        group (a login), so a token known before the login is useless after it.
        """
        ...

    def save(self, session: Session) -> None:
        """Persist a dirty session's state (the middleware calls this at request end)."""
        ...

    def delete(self, session_id: str) -> None:
        """Remove a session from the store."""
        ...

    def purge_expired(self) -> int:
        """Remove every expired session; return how many were purged."""
        ...

    def dump(self) -> dict[str, Any]:
        """Serialize the sessions for persistence."""
        ...

    def restore(self, data: dict[str, Any]) -> None:
        """Restore sessions from serialized data."""
        ...

    def save_snapshot(self, path: str | Path) -> int:
        """Write every live session to *path* at shutdown; return how many were saved.

        The default does nothing, writes no file and returns ``0``: a store
        that persists on its own needs no snapshot.
        """
        return 0

    def load_snapshot(self, path: str | Path) -> int:
        """Load the sessions of a ``save_snapshot`` file at startup; return how many.

        The default does nothing and returns ``0``: a store that persists on
        its own needs no snapshot.
        """
        return 0


class MemorySessionStore(SessionStore):
    """In-memory session store — the default implementation."""

    __slots__ = ("_sessions", "_tokens", "_default_ttl", "_last_purge")

    def __init__(self, default_ttl: int = 3600) -> None:
        """Initialize an empty store with a default TTL for new sessions."""
        self._sessions: dict[str, Session] = {}
        self._tokens: dict[str, str] = {}   # cookie token -> session id
        self._default_ttl = default_ttl
        self._last_purge = time.time()

    def get(self, session_id: str) -> Session | None:
        """Retrieve a session by id; drop and return ``None`` if it has expired."""
        session = self._sessions.get(session_id)
        if session is None:
            return None
        if session.is_expired():
            self.delete(session_id)
            return None
        session.touch()
        return session

    def get_by_token(self, token: str) -> Session | None:
        """Retrieve a session by its cookie token; ``get`` applies the expiry."""
        session_id = self._tokens.get(token)
        return self.get(session_id) if session_id is not None else None

    def create(self, avatar: Avatar | None = None) -> Session:
        """Create a session (default TTL); a delta-checked mass reap runs first.

        The reap is opportunistic AND throttled: it runs only when
        ``PURGE_INTERVAL`` has elapsed since the last one, so a burst of
        creates never pays a full-store scan each time.
        """
        if time.time() - self._last_purge > PURGE_INTERVAL:
            self.purge_expired()
        session = Session(
            session_id=secrets.token_urlsafe(32),
            avatar=avatar,
            ttl=self._default_ttl,
            token=secrets.token_urlsafe(32),
        )
        self._sessions[session.id] = session
        self._tokens[session.token] = session.id
        return session

    def renew_token(self, session: Session) -> None:
        """Index the session under a new token and drop the old one."""
        self._tokens.pop(session.token, None)
        session.change_token(secrets.token_urlsafe(32))
        self._tokens[session.token] = session.id

    def save(self, session: Session) -> None:
        """No-op: the in-memory store holds the live object, so it is already saved."""

    def delete(self, session_id: str) -> None:
        """Remove a session and its token from the store (a no-op if absent)."""
        session = self._sessions.pop(session_id, None)
        if session is not None:
            self._tokens.pop(session.token, None)

    def purge_expired(self) -> int:
        """Drop every expired session from the store; return the count purged."""
        self._last_purge = time.time()
        expired = [sid for sid, session in self._sessions.items() if session.is_expired()]
        for sid in expired:
            self.delete(sid)
        return len(expired)

    def dump(self) -> dict[str, Any]:
        """Serialize token, meta and every keyed avatar's identity and group (never tags or data)."""
        return {
            session_id: {
                "token": session.token,
                "meta": dict(session.meta),
                "avatars": {
                    key: {"identity": avatar.identity, "group": avatar.group}
                    for key, avatar in session.avatars.items()
                },
            }
            for session_id, session in self._sessions.items()
        }

    def save_snapshot(self, path: str | Path) -> int:
        """Pickle EVERY live session — data Bag INCLUDED — to *path*.

        The development survival line (``kajenn serve --name``): the whole
        store crosses a restart through one pickle file. This deliberately
        supersedes the ``dump``/``restore`` contract ("the data Bag is never
        persisted") for the snapshot path. Expired sessions are reaped first;
        parent directories are created. Returns how many sessions were saved.
        """
        self.purge_expired()
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(pickle.dumps(self._sessions))
        return len(self._sessions)

    def load_snapshot(self, path: str | Path) -> int:
        """Repopulate the store from a ``save_snapshot`` file, dropping expired ones.

        A live session with a cookie token comes back whole (data Bag included).
        Skip pre-token sessions: their old cookie contained the session id.
        Return the number restored.
        """
        sessions: dict[str, Session] = pickle.loads(Path(path).read_bytes())
        kept = {
            sid: session for sid, session in sessions.items()
            if getattr(session, "token", None) and not session.is_expired()
        }
        self._sessions.update(kept)
        self._tokens.update({session.token: sid for sid, session in kept.items()})
        return len(kept)

    def restore(self, data: dict[str, Any]) -> None:
        """Restore non-expired sessions from ``dump()`` output (token, meta, avatars without tags)."""
        for session_id, session_data in data.items():
            if not session_data.get("token"):
                continue  # As for snapshots, pre-token sessions require a fresh sign-in.
            meta = session_data["meta"]
            avatars = session_data["avatars"]
            root = avatars.get(Session.ROOT_AVATAR_KEY)
            session = Session(
                session_id=session_id,
                avatar=Avatar(root["identity"], group=root["group"]) if root else None,
                ttl=meta["ttl"],
                token=session_data["token"],
            )
            for key, avatar_data in avatars.items():
                if key != Session.ROOT_AVATAR_KEY:
                    session.attach_avatar(
                        Avatar(avatar_data["identity"], group=avatar_data["group"]), key
                    )
            session.clear_dirty()
            session.meta["created_at"] = meta["created_at"]
            session.meta["last_access"] = meta["last_access"]
            if not session.is_expired():
                self._sessions[session_id] = session
                self._tokens[session.token] = session_id
