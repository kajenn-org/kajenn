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

The process starts with two environment variables: ``KAJENN_KBUS_PARENT``, the
URL of the server with the name and the token of the application, and
``KAJENN_KBUS_OPTIONS``, a JSON object with what the connection needs
(``limits``, ``cafile``). It removes both from its environment, then:

1. it connects to the server;
2. it calls ``server.configuration`` with its protocol number, and loads only
   the answer to that call;
3. it builds the application over a ``RemoteParent`` and runs its startup;
4. it calls ``server.joined``: from then on the server sends requests.

SIGTERM, SIGINT or the loss of the connection ends it. It opens no HTTP listener
and reads no configuration file. Each ``--path`` is a folder that Python imports
from: the server gives the ones of its own that the application can need.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import ssl
import sys
import time
from importlib.metadata import version
from typing import Any

import kbus
from genro_toolbox.smartasync import set_sync

from ..config.transport import load_configuration
from ..kbus_service import PROTOCOL, SERVER_MEMBER
from ..spawner import OPTIONS_VARIABLE, PARENT_VARIABLE
from .parent import RemoteParent


async def serve(folders: list[str]) -> None:
    """Run the application until the server, or a signal, ends the process."""
    # The storage nodes are synchronous here as in the server (StorageMixin).
    # Every task of this process inherits it, thus it comes before the first one.
    set_sync()
    stop = asyncio.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(number, stop.set)
    scheme, _, rest = os.environ.pop(PARENT_VARIABLE).partition("://")
    options = json.loads(os.environ.pop(OPTIONS_VARIABLE))
    credentials, _, location = rest.partition("@")
    code, _, token = credentials.partition(":")
    parent: RemoteParent | None = None

    async def handler(message: kbus.Message, reply: Any) -> None:
        if message.meta["from"] != SERVER_MEMBER:
            raise kbus.Refused("only the server speaks to the process of an application")
        if parent is None:
            raise kbus.Refused(f"application {code!r} is not built")
        await parent.serve(message, reply)

    member = kbus.Member(code, secret=token, handler=handler,
                         limits=kbus.Limits(**options["limits"]))
    context = ssl.create_default_context(cafile=options["cafile"]) if scheme == "wss" else None
    await member.connect(f"{scheme}://{location}", ssl=context)
    try:
        answer = await member.call(f"{SERVER_MEMBER}.configuration", kbus.Message(
            {"protocol": PROTOCOL, "version": version("kajenn")}))
        sys.path[:0] = folders
        parent = RemoteParent(load_configuration(answer.payload), code, member)
        began = time.perf_counter()
        await parent.lifespan.startup()
        parent.process_metrics.record_startup(time.perf_counter() - began)
        try:
            await parent.join()
            ended = asyncio.create_task(member.connected.wait_closed())
            stopped = asyncio.create_task(stop.wait())
            await asyncio.wait({ended, stopped}, return_when=asyncio.FIRST_COMPLETED)
            ended.cancel()
            stopped.cancel()
        finally:
            await parent.removed()
            await member.close()
            await parent.lifespan.shutdown()
    finally:
        await member.close()


def main() -> None:
    """Read the command line and run the process."""
    parser = argparse.ArgumentParser(prog="python -m kajenn.remote", description=__doc__)
    parser.add_argument("--path", action="append", default=[],
                        help="a folder that Python imports from; it can be repeated")
    asyncio.run(serve(parser.parse_args().path))


if __name__ == "__main__":
    main()
