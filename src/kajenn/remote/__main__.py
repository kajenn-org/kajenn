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

"""``python -m kajenn.remote``: the life of the process of one remote application.

The process finds its server in the environment (``ServerEntry``), then:

1. it connects to the server;
2. it calls ``server.configuration`` with its protocol number, and loads only
   the answer to that call;
3. it builds the application over a ``RemoteParent`` and runs its startup;
4. it calls ``server.joined``: from then on the server sends requests.

SIGTERM, SIGINT or the loss of the connection ends it. A signal that arrives
during the startup of the application takes effect when the startup ends: the
process then does not join. It reads no
configuration file. Each ``--path`` is a folder that Python imports from: the
server gives the ones of its own that the application can need.

A process that the server starts ends at the first error of steps 1 and 2: the
server starts it again. A process that a platform starts has ``--wait``: it
repeats these two steps until the server answers. After them it does not wait
any more: when ``on_startup`` raises it tells the server and ends with code 1,
and when it loses the connection it ends. The platform starts it again.

One loss does not end it: the one during the startup of the application. An
``on_startup`` that blocks the event loop does not answer the pings of the
server, which then closes the connection. The process enters again after the
startup, and does not build the application a second time.

``KAJENN_WORKER_PROBE_PORT`` opens a port with the two answers of
``ProbeServer``. Without it the process opens no listener.
``KAJENN_WORKER_STARTUP_TIMEOUT`` is how many seconds the construction of the
application can take before ``/live`` says 503.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
from types import FrameType
from typing import Any

import kbus
from genro_toolbox.smartasync import set_sync

from ..config.transport import load_configuration
from ..kbus_service import SERVER_MEMBER
from ..lifespan import FatalBootError
from .entry import ATTEMPT_TIMEOUT, ServerEntry
from .health import Health, ProbeServer
from .parent import RemoteParent

logger = logging.getLogger(__name__)

#: The environment variables of the probes, and the default of the second one.
PROBE_PORT_VARIABLE = "KAJENN_WORKER_PROBE_PORT"
STARTUP_TIMEOUT_VARIABLE = "KAJENN_WORKER_STARTUP_TIMEOUT"
STARTUP_TIMEOUT = "300"

#: Seconds the goodbye to the server can take: a blocked server does not answer it.
GOODBYE_TIMEOUT = 5.0


class StopRequest:
    """SIGTERM or SIGINT, received by this process.

    ``requested`` is true as soon as Python handles the signal, also inside code
    that blocks the event loop. A handler of the event loop would run only some
    turns after that code: the process could join in the meantime.
    """

    def __init__(self) -> None:
        self.requested = False
        self._event = asyncio.Event()
        self._loop = asyncio.get_running_loop()
        for number in (signal.SIGTERM, signal.SIGINT):
            signal.signal(number, self._receive)

    def _receive(self, number: int, frame: FrameType | None) -> None:  # noqa: ARG002
        self.requested = True
        self._loop.call_soon_threadsafe(self._event.set)

    async def wait(self) -> None:
        """Return when a signal arrived."""
        await self._event.wait()


async def serve(folders: list[str], wait: bool) -> int:
    """Run the application until the server, or a signal, ends the process.

    Returns the exit code of the process.
    """
    # The storage nodes are synchronous here as in the server (StorageMixin).
    # Every task of this process inherits it, thus it comes before the first one.
    set_sync()
    stop = StopRequest()
    startup_timeout = float(os.environ.pop(STARTUP_TIMEOUT_VARIABLE, STARTUP_TIMEOUT))
    probe_port = os.environ.pop(PROBE_PORT_VARIABLE, None)
    health = Health(startup_timeout)
    if probe_port is not None:
        ProbeServer(int(probe_port), health)
    beating = asyncio.create_task(health.beat())
    entry = ServerEntry(os.environ)
    parent: RemoteParent | None = None

    async def handler(message: kbus.Message, reply: Any) -> None:
        if message.meta["from"] != SERVER_MEMBER:
            raise kbus.Refused("only the server speaks to the process of an application")
        if parent is None:
            raise kbus.Refused(f"application {entry.code!r} is not built")
        await parent.serve(message, reply)

    entering = asyncio.create_task(entry.enter(handler) if wait else entry.attempt(handler))
    await first_of(entering, asyncio.create_task(stop.wait()))
    if entering.cancelled():
        return 0
    member, configuration = entering.result()
    try:
        if stop.requested:
            return 0
        health.building()
        sys.path[:0] = folders
        parent = RemoteParent(load_configuration(configuration), entry.code, member)
        began = time.perf_counter()
        try:
            await parent.lifespan.startup()
        except FatalBootError:
            if wait:
                await tell_failure(parent)
            raise
        started = entry.code not in parent.lifespan.failed_startups
        parent.process_metrics.record_startup(time.perf_counter() - began)
        try:
            if wait and not started:
                await tell_failure(parent)
                return 1
            try:
                if not await join(parent, started, stop):
                    return 0
            except kbus.LinkLost:
                if stop.requested:
                    return 0
                if not wait:
                    raise
                logger.warning("application %r lost its server while it started: it enters again",
                               entry.code)
                entering_again = asyncio.create_task(entry.enter_again(handler, configuration))
                await first_of(entering_again, asyncio.create_task(stop.wait()))
                if entering_again.cancelled():
                    return 0
                member = entering_again.result()
                parent.use_member(member)
                if not await join(parent, started, stop):
                    return 0
            if started:
                health.serving()
            await first_of(asyncio.create_task(member.connected.wait_closed()),
                           asyncio.create_task(stop.wait()))
        finally:
            health.leaving()
            await parent.removed()
            await say_goodbye(member)
            await parent.lifespan.shutdown()
    finally:
        await say_goodbye(member)
        beating.cancel()
    return 0


async def first_of(*tasks: asyncio.Task[Any]) -> None:
    """Wait until one of ``tasks`` ends, then cancel the others and wait for them."""
    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in tasks:
        task.cancel()
    await asyncio.wait(tasks)


async def join(parent: RemoteParent, started: bool, stop: StopRequest) -> bool:
    """Tell the server that the startup ended; false when this process must end instead.

    After a signal nothing is sent. A signal during the call ends the wait for
    the answer: the server can have it already.
    """
    if stop.requested:
        return False
    joining = asyncio.create_task(parent.join(started))
    await first_of(joining, asyncio.create_task(stop.wait()))
    if not joining.cancelled():
        joining.result()
    return not stop.requested


async def tell_failure(parent: RemoteParent) -> None:
    """Tell the server that the application did not start, without waiting for it too long."""
    with contextlib.suppress(TimeoutError, kbus.Error):
        async with asyncio.timeout(ATTEMPT_TIMEOUT):
            await parent.join(False)


async def say_goodbye(member: kbus.Member) -> None:
    """Close the connection, within ``GOODBYE_TIMEOUT`` seconds."""
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(GOODBYE_TIMEOUT):
            await member.close()


def main() -> None:
    """Read the command line and run the process."""
    parser = argparse.ArgumentParser(prog="python -m kajenn.remote", description=__doc__)
    parser.add_argument("--path", action="append", default=[],
                        help="a folder that Python imports from; it can be repeated")
    parser.add_argument("--wait", action="store_true",
                        help="wait for the server until it answers: for a process that a "
                             "platform starts")
    arguments = parser.parse_args()
    sys.exit(asyncio.run(serve(arguments.path, arguments.wait)))


if __name__ == "__main__":
    main()
