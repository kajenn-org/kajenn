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

"""Spawners: who starts the process of a remote application.

A spawner is told a role (``application:<code>``, what the process does), the URL the process
connects to — ``<scheme>://<code>:<token>@<location>`` — and the variables
of the server that it receives. ``ensure`` starts the process without waiting for it to join;
``stop`` ends it; ``joined`` records that it joined; ``relaunch`` ensures
again a role whose member was lost or whose process ended without the server
stopping it. ``on_exit(role)`` reports such an end. The backend is chosen by
the ``spawner`` value of the configuration through ``SPAWNERS``.

``prepared`` is the value for a process that a platform starts, for example in a
container: its backend starts, stops and restarts nothing.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import sys
import time
from collections.abc import Sequence
from typing import Any, Callable

__all__ = ["OPTIONS_VARIABLE", "PARENT_VARIABLE", "PREPARED", "SPAWNERS", "PreparedSpawner",
           "Spawner", "SubprocessSpawner"]

#: The environment variable carrying the URL a spawned process connects to.
PARENT_VARIABLE = "KAJENN_KBUS_PARENT"

#: The environment variable with what the process needs before it connects: a
#: JSON object with the ``limits`` of the kbus and the ``cafile``.
OPTIONS_VARIABLE = "KAJENN_KBUS_OPTIONS"

#: The ``spawner`` value of an application whose process a platform starts.
PREPARED = "prepared"

#: What Python and the C library read from the environment. They describe the
#: machine: a process on the machine of the server receives them.
SYSTEM_VARIABLES = ("PATH", "HOME", "TMPDIR", "TZ", "LANG", "LC_ALL", "LC_CTYPE")


class Spawner:
    """The interface every backend implements.

    ``folders`` are the folders, on this machine, that the process imports from.
    """

    #: False when a platform starts the processes: the server then admits them
    #: with the ``worker_credential`` of the application, and calls neither
    #: ``ensure`` nor ``relaunch``.
    starts_processes = True

    def __init__(
        self,
        *,
        folders: Sequence[str] = (),
        shutdown_timeout: float = 5.0,
        on_exit: Callable[..., Any] | None = None,
    ) -> None:
        self.folders = folders
        self.shutdown_timeout = shutdown_timeout
        self.on_exit = on_exit

    @property
    def running(self) -> int | None:
        """How many processes still run; ``None`` when this backend does not know."""
        return None

    async def ensure(self, role: str, *, url: str, environment: dict[str, str]) -> None:
        """Start the process playing ``role`` with ``url`` and ``environment``.

        ``environment`` is all that the process receives from the server, the
        two variables that start it included: ``url`` goes into ``PARENT_VARIABLE``.
        The spawner adds only what belongs to the machine of the process.
        """
        raise NotImplementedError

    async def stop(self, role: str) -> None:
        """End the process playing ``role``."""
        raise NotImplementedError

    def joined(self, role: str) -> None:
        """Record that the process of ``role`` joined."""
        raise NotImplementedError

    def can_restart(self, role: str) -> bool:
        """Whether the server may request a manual restart of this role."""
        return False

    def relaunch(
        self,
        role: str,
        *,
        mint: Callable[[], dict[str, Any]],
    ) -> None:
        """Ensure ``role`` again after its member was lost or its process ended.

        ``mint`` gives the new ``url`` and ``environment``, read when the
        process starts. A relaunch asked while another one waits is ignored.
        """
        raise NotImplementedError


class PreparedSpawner(Spawner):
    """The processes are started, stopped and restarted by a platform."""

    starts_processes = False

    async def stop(self, role: str) -> None:
        """Nothing to stop here: the server disconnects the process."""

    def joined(self, role: str) -> None:
        """Nothing to record here."""


class SubprocessSpawner(Spawner):
    """Run each role as ``python -P -m kajenn.remote --path <folder>...``.

    The URL travels in the environment variable ``KAJENN_KBUS_PARENT``, never
    on the command line. ``-P`` keeps the working directory out of the import
    path: only ``folders`` are added to it. Every started process is watched: an exit that
    ``stop`` did not request, before or after it joined, calls
    ``on_exit(role)``. A relaunch waits for the previous process to end and
    starts the new one at least the backoff after the previous start. The
    backoff starts at ``RELAUNCH_INTERVAL``, doubles at every relaunch up to
    ``RELAUNCH_CEILING``, and starts over when the process stayed joined
    ``RELAUNCH_RESET`` seconds. A relaunch is never queued twice for one role;
    attempts are not limited.
    """

    RELAUNCH_INTERVAL = 1.0
    RELAUNCH_CEILING = 30.0
    RELAUNCH_RESET = 60.0

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.processes: dict[str, asyncio.subprocess.Process] = {}
        self.started_at: dict[str, float] = {}
        self.joined_at: dict[str, float] = {}
        self.backoff: dict[str, float] = {}
        self.relaunches: dict[str, asyncio.Task[None]] = {}
        self.watchers: dict[str, asyncio.Task[None]] = {}
        self.logger = logging.getLogger(__name__)

    @property
    def running(self) -> int:
        return sum(1 for process in self.processes.values() if process.returncode is None)

    async def ensure(self, role: str, *, url: str, environment: dict[str, str]) -> None:
        process = self.processes.get(role)
        if process is not None and process.returncode is None:
            return
        process = self.processes[role] = await asyncio.create_subprocess_exec(
            sys.executable, "-P", "-m", "kajenn.remote",
            *(word for folder in self.folders for word in ("--path", folder)),
            env={**{name: os.environ[name] for name in SYSTEM_VARIABLES if name in os.environ},
                 **environment, PARENT_VARIABLE: url},
        )
        self.started_at[role] = time.monotonic()
        self.joined_at.pop(role, None)
        self.watchers[role] = asyncio.create_task(self._watch(role, process))

    def joined(self, role: str) -> None:
        self.joined_at[role] = time.monotonic()

    def can_restart(self, role: str) -> bool:
        process = self.processes.get(role)
        return (process is not None and process.returncode is None
                and role not in self.relaunches)

    def relaunch(
        self,
        role: str,
        *,
        mint: Callable[[], dict[str, Any]],
    ) -> None:
        if role not in self.processes or role in self.relaunches:
            return
        self.relaunches[role] = asyncio.create_task(self._relaunch(role, mint))

    async def _watch(self, role: str, process: asyncio.subprocess.Process) -> None:
        """Wait for ``process`` to end; an end ``stop`` did not request calls ``on_exit``."""
        await process.wait()
        if self.processes.get(role) is process and role not in self.relaunches:
            self.logger.warning("Process of %s ended with code %s", role, process.returncode)
            await self._report_exit(role)

    async def _report_exit(self, role: str) -> None:
        """Run ``on_exit(role)``, sync or async; its failure is logged, never raised."""
        if self.on_exit is None:
            return
        try:
            result = self.on_exit(role)
            if inspect.isawaitable(result):
                await result
        except Exception:
            self.logger.exception("on_exit of %s failed", role)

    async def _relaunch(self, role: str, mint: Callable[[], dict[str, Any]]) -> None:
        """End the previous process, wait the backoff, start the new one; a failure is logged."""
        try:
            await self._end(self.processes[role])
            now = time.monotonic()
            joined_at = self.joined_at.get(role)
            if joined_at is not None and now - joined_at >= self.RELAUNCH_RESET:
                self.backoff.pop(role, None)
            backoff = self.backoff.get(role, self.RELAUNCH_INTERVAL)
            self.backoff[role] = min(backoff * 2, self.RELAUNCH_CEILING)
            delay = self.started_at[role] + backoff - now
            if delay > 0:
                await asyncio.sleep(delay)
            await self.ensure(role, **mint())
        except Exception:
            self.logger.exception("%s did not start again", role)
        finally:
            self.relaunches.pop(role, None)

    async def stop(self, role: str) -> None:
        """Cancel a pending relaunch, terminate the process, kill it past ``shutdown_timeout``."""
        relaunch = self.relaunches.pop(role, None)
        if relaunch is not None:
            await cancel_and_wait(relaunch)
        process = self.processes.pop(role, None)
        if process is not None:
            await self._end(process)
        watcher = self.watchers.pop(role, None)
        if watcher is not None:
            await cancel_and_wait(watcher)

    async def _end(self, process: asyncio.subprocess.Process) -> None:
        """Terminate ``process``, then kill it past ``shutdown_timeout``."""
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), self.shutdown_timeout)
            except TimeoutError:
                process.kill()
        await process.wait()


async def cancel_and_wait(task: asyncio.Task[Any]) -> None:
    """Cancel ``task`` and wait for it to end.

    The ``CancelledError`` of ``task`` is absorbed; a cancellation of the task
    calling this function is re-raised.
    """
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise


SPAWNERS: dict[str, type[Spawner]] = {
    PREPARED: PreparedSpawner, "subprocess": SubprocessSpawner}
