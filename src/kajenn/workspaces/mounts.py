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

"""The approved applications of a workspace on its running Kajenn server.

``WorkspaceMounts`` mounts revisions through ``/_server/applications`` and
keeps, for each application, the code of the revision that serves it:

- ``publish`` mounts the new revision beside the old one, waits until it is
  enabled and calls its probe route. Then it writes the revision to the store,
  moves the route and removes the old revision. On a failure it removes the
  new one: the old revision, its route and the store stay as they were.
- ``withdraw`` takes the application out of the store, closes its route and
  removes its revision.
- ``restore`` mounts what the store holds, after a start or a replacement.

The store holds only revisions that passed ``publish``. A draft is never in it,
and an application mounted by another hand is neither routed nor restored.

``route_list`` is the gate: whoever forwards public traffic sends an
application only to the code found there. A revision has the mount
``<application>_<revision>`` and answers on it before its probe passed, so
that mount must not be public by itself.

Every revision mounts on the same server: the other applications, their
processes and their connections are not touched.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any

from kajenn.exceptions import KBusCallError
from kajenn.server_app.server_sections.applications_section import SERVER_ADMIN_TAG
from kajenn.session.avatar import Avatar

if TYPE_CHECKING:
    from genro_storage import StorageNode

    from kajenn.asgi_server import AsgiServer

__all__ = ["ApprovedRevision", "MountFailed", "RevisionStore", "WorkspaceMounts"]

#: Seconds between two reads of the state of a revision being mounted.
STATE_POLL_SECONDS = 0.05

#: The two make an application code. A revision has no ``_``, so
#: ``<application>_<revision>`` names one pair only.
APPLICATION = re.compile(r"[a-z][a-z0-9_]*")
REVISION = re.compile(r"[a-z0-9]+")


class MountFailed(RuntimeError):
    """A revision did not mount or did not pass its probe; nothing changed."""


@dataclass(frozen=True, slots=True)
class ApprovedRevision:
    """One immutable revision of an application, approved by the portal.

    ``app_class`` and ``params`` are those of ``/_server/applications/add``:
    the class is trusted code already installed in the runtime. ``probe`` is
    the path, inside the application, of a route without arguments that
    answers without credentials when the revision works.
    """

    application: str
    revision: str
    app_class: str
    probe: str
    params: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not (APPLICATION.fullmatch(self.application) and REVISION.fullmatch(self.revision)):
            raise ValueError(f"not a revision name: {self.application!r} {self.revision!r}")

    @property
    def code(self) -> str:
        """The application code and the mount of this revision."""
        return f"{self.application}_{self.revision}"


class RevisionStore:
    """The approved revisions in one JSON file, on a storage that survives the runtime.

    ``node`` is a ``genro_storage`` node; its mount decides where the file
    lives. A replaced runtime finds its applications only when that place is
    outside the runtime.
    """

    def __init__(self, node: StorageNode) -> None:
        self.node = node

    def load_revisions(self) -> dict[str, ApprovedRevision]:
        """The approved revision of each application; none when there is no file."""
        if not self.node.exists():
            return {}
        revisions = [ApprovedRevision(**row) for row in json.loads(self.node.read_text())]
        return {revision.application: revision for revision in revisions}

    def save_revisions(self, revisions: dict[str, ApprovedRevision]) -> None:
        """Write the whole set, replacing the file."""
        self.node.write_text(json.dumps([asdict(one) for one in revisions.values()], indent=2))


class WorkspaceMounts:
    """The applications of one workspace on ``server``; one instance per server.

    ``mount_timeout`` bounds, in seconds, the wait for a revision to become
    enabled, and then its probe.
    """

    def __init__(
        self, server: AsgiServer, store: RevisionStore, *, mount_timeout: float = 30.0
    ) -> None:
        self.server = server
        self.store = store
        self.mount_timeout = mount_timeout
        self._approved: dict[str, ApprovedRevision] | None = None
        self._routes: dict[str, str] = {}
        self._lock = asyncio.Lock()

    @property
    def approved(self) -> dict[str, ApprovedRevision]:
        """The approved revision of each application; ``RuntimeError`` before ``restore``."""
        if self._approved is None:
            raise RuntimeError("the approved revisions are not loaded: call restore first")
        return self._approved

    @property
    def route_list(self) -> dict[str, str]:
        """The code that serves each application: only what mounted and passed its probe."""
        return dict(self._routes)

    @property
    def mounts_ready(self) -> bool:
        """Whether every approved application is served; ``False`` before ``restore``."""
        return self._approved is not None and self._approved.keys() == self._routes.keys()

    async def restore(self) -> dict[str, str]:
        """Mount every approved revision that is not served yet.

        Returns the error of each application that did not mount. The others
        are served, the failed ones stay approved, and a new call tries again.
        """
        async with self._lock:
            if self._approved is None:
                self._approved = await self.server.run_sync(self.store.load_revisions)
            failures = {}
            for application, revision in self.approved.items():
                if application in self._routes:
                    continue
                try:
                    await self.mount_revision(revision)
                except MountFailed as failure:
                    failures[application] = str(failure)
                else:
                    self._routes[application] = revision.code
            return failures

    async def publish(self, revision: ApprovedRevision) -> None:
        """Serve ``revision`` in place of the one served now.

        A second call with the served revision does nothing. ``ValueError``
        when the same revision name carries other content. ``MountFailed``
        when it does not mount or its probe fails.
        """
        async with self._lock:
            current = self.approved.get(revision.application)
            served = self._routes.get(revision.application)
            if current is not None and current.code == revision.code:
                if current != revision:
                    raise ValueError(f"revision {revision.code!r} is approved with other content")
                if served is not None:
                    return
            await self.mount_revision(revision)
            try:
                await self.save_approved({**self.approved, revision.application: revision})
            except BaseException:
                await self.change_application("remove", revision.code)
                raise
            self._routes[revision.application] = revision.code
            if served is not None:
                await self.change_application("remove", served)

    async def withdraw(self, application: str) -> None:
        """Stop serving ``application``; ``LookupError`` when it is not approved."""
        async with self._lock:
            if application not in self.approved:
                raise LookupError(f"no approved application {application!r}")
            await self.save_approved(
                {name: one for name, one in self.approved.items() if name != application})
            served = self._routes.pop(application, None)
            if served is not None:
                await self.change_application("remove", served)

    async def save_approved(self, revisions: dict[str, ApprovedRevision]) -> None:
        """Write ``revisions`` to the store, then keep them."""
        await self.server.run_sync(self.store.save_revisions, revisions)
        self._approved = revisions

    async def mount_revision(self, revision: ApprovedRevision) -> None:
        """Add ``revision``, wait until it is enabled, call its probe; remove it on a failure."""
        try:
            await self.change_application("add", revision.code, app_class=revision.app_class,
                                          params=revision.params)
        except KBusCallError as refused:
            raise MountFailed(f"{revision.code}: {refused}") from refused
        try:
            async with asyncio.timeout(self.mount_timeout):
                while not self.server.is_enabled(revision.code):
                    if revision.code not in self.server.applications:
                        raise MountFailed(f"{revision.code}: its process did not start")
                    await asyncio.sleep(STATE_POLL_SECONDS)
            await self.server.kbus_call(f"/{revision.code}/{revision.probe}",
                                        timeout=self.mount_timeout)
        except BaseException as failure:
            if revision.code in self.server.applications:
                await self.change_application("remove", revision.code)
            if isinstance(failure, TimeoutError):
                raise MountFailed(f"{revision.code}: not ready in "
                                  f"{self.mount_timeout} seconds") from failure
            if isinstance(failure, KBusCallError):
                raise MountFailed(f"{revision.code}: its probe failed: {failure}") from failure
            raise

    async def change_application(self, change: str, code: str, **data: Any) -> None:
        """Call the route ``change`` of ``/_server/applications`` for ``code``."""
        await self.server.kbus_call(f"/_server/applications/{change}", {"code": code, **data},
                                    auth=Avatar("workspace", [SERVER_ADMIN_TAG]))
