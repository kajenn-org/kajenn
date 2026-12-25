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

"""The server's single thread pool for blocking work (SPECIFICATION.md §4, D2).

``WorkPool`` wraps one ``concurrent.futures.ThreadPoolExecutor`` and is held by
the server as a dual parent-child (``self.server``). Async handlers stay on the
event loop; only sync handlers reach the pool, dispatched through
``BaseServer.run_sync`` via ``executor.submit``.

Lazily provisioned: the executor is created on the first dispatch, on the
running loop and never at boot, and torn down at lifespan shutdown only if it
was ever provisioned.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from .application_parent import ApplicationParent

__all__ = ["WorkPool"]


class WorkPool:
    """One thread pool for blocking (sync) handlers, owned by the server.

    Constructor kwarg: ``max_threads`` — the executor's ``max_workers``
    (``None`` uses the stdlib default: ``min(32, cpus + 4)``, where ``cpus``
    are the CPUs granted to the process on interpreters that have
    ``os.process_cpu_count``, the machine's on older ones). Threads are
    named ``kajenn-pool*`` so a handler can assert it ran off the loop.
    """

    def __init__(self, server: ApplicationParent, max_threads: int | None = None) -> None:
        self.server = server
        self._max_threads = max_threads
        self._executor: ThreadPoolExecutor | None = None
        self._busy = 0
        self._total = 0

    @property
    def provisioned(self) -> bool:
        """Whether the executor exists yet (a sync dispatch has happened)."""
        return self._executor is not None

    @property
    def metrics(self) -> dict[str, int]:
        """Pressure gauges of the pool: the slots that exist, the calls in flight.

        ``busy`` counts every ``run()`` entered and not yet exited — DEMAND, not
        slots held: past saturation the excess is queued inside the executor and
        still counts, so ``busy`` can exceed ``total`` (the consumers clamp).

        Zeros until the executor is provisioned — before the first sync dispatch
        there is nothing to measure, and reporting the configured size of a pool
        that does not exist would read as pressure that isn't there.

        ``total`` mirrors our own argument resolution, frozen at provision —
        never a private executor attribute.
        """
        if not self.provisioned:
            return {"total": 0, "busy": 0}
        return {"total": self._total, "busy": self._busy}

    @property
    def executor(self) -> ThreadPoolExecutor:
        """The pool's executor, created on first access (lazy provisioning).

        The moment of truth for ``total``: the slot count is resolved and
        frozen HERE, where the stdlib takes the same decision — from the CPUs
        granted to the process (``os.process_cpu_count``) on interpreters that
        have it, the machine's otherwise, exactly mirroring the executor's own
        default on each. A later affinity change cannot move the threads the
        pool already built, so the frozen number stays the true one.
        """
        if self._executor is None:
            cpus = getattr(os, "process_cpu_count", os.cpu_count)() or 1
            self._total = self._max_threads if self._max_threads is not None else min(32, cpus + 4)
            self._executor = ThreadPoolExecutor(
                max_workers=self._max_threads,
                thread_name_prefix="kajenn-pool",
            )
        return self._executor

    async def run(self, fn: Callable[..., Any], *args: Any) -> Any:
        """Run blocking ``fn`` on a pool thread, provisioning on first call.

        The caller's context is copied into the worker thread (what
        ``asyncio.to_thread`` does), so a sync handler sees the loop-side
        ContextVars — e.g. the registry's current request.

        Cancellation (#89): work still queued is withdrawn and the
        ``CancelledError`` propagates at once. Work already running cannot be
        stopped, so ``run`` waits for it to end — further cancellations while
        waiting are absorbed — and only then re-raises the original
        ``CancelledError``: the call's cleanups never overlap the thread still
        using its resources, and ``busy`` keeps counting it until it ends. The
        cancellation wins: the worker's result is dropped, its exception logged.

        Every call whose function starts is observed in
        ``server.process_metrics``: the time from the submit to the start in a
        pool thread, and the time the function runs. Work withdrawn before it
        started is not observed.
        """
        ctx = contextvars.copy_context()
        self._busy += 1
        try:
            work = self.executor.submit(ctx.run, self._timed, time.perf_counter(), fn, *args)
            outcome = asyncio.wrap_future(work)
            # asyncio.wait, not asyncio.shield: a cancelled wait leaves the
            # work running like shield does, but since Python 3.14 shield also
            # reports the work's late exception to the loop's exception
            # handler, a second report of the error logged below.
            try:
                await asyncio.wait({outcome})
            except asyncio.CancelledError:
                if work.cancel():
                    raise
                while not outcome.done():
                    try:
                        await asyncio.wait({outcome})
                    except asyncio.CancelledError:
                        pass
                if outcome.exception() is not None:
                    logging.getLogger(__name__).error(
                        "Pool work %r raised after its caller was cancelled",
                        fn,
                        exc_info=outcome.exception(),
                    )
                raise
            return outcome.result()
        finally:
            self._busy -= 1

    def _timed(self, submitted: float, fn: Callable[..., Any], *args: Any) -> Any:
        """Run ``fn`` in the pool thread and observe its queue and run time."""
        started = time.perf_counter()
        try:
            return fn(*args)
        finally:
            self.server.process_metrics.record_pool_call(
                started - submitted, time.perf_counter() - started)

    def shutdown(self, wait: bool = True) -> None:
        """Tear the executor down — a no-op if it was never provisioned.

        Resets the lazy slot so a later dispatch re-provisions: a server
        reused through repeated ``serve()`` rounds keeps working.
        """
        if self.provisioned:
            self.executor.shutdown(wait=wait)
            self._executor = None
            self._total = 0
