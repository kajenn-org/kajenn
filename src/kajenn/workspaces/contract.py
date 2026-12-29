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

"""The contract between a portal and what runs one Kajenn runtime per workspace.

A ``WorkspaceProvider`` creates, resizes, stops and releases the runtime of a
workspace. It keeps the credentials and the object definitions of its platform
to itself. This module imports only the standard library: a provider that does
not install kajenn can carry a copy of this file.

Boundary: the port is synchronous and trusted. The caller authenticates the
user, authorizes the workspace and turns the subscription into a profile
before it calls. Never expose the port to a browser. ``WorkspaceService``
checks scope, grants and answers in front of a provider.

Generations. Each accepted transition of a workspace has a ``generation``, a
positive integer greater than the one before. ``generation`` in a status is
the requested one, ``observed_generation`` the last one that converged. After
``suspend``, ``ensure`` with a newer generation starts the runtime again.
``ensure``                   with a newer generation and another profile changes the size.

Retries. After a timeout the caller sends the same arguments with the same
``idempotency_key``. The provider answers with the same operation, also after
its own restart. It keeps keys, operations and generations in durable storage.
A replay never starts again a runtime that a newer generation stopped. A key
of 64 lowercase hexadecimal characters is valid for every provider.

Failures. ``ProviderRejected`` is a refusal: nothing changed, and ``code`` says
why. ``ConnectionError`` and ``TimeoutError`` mean that the result is unknown.
A provider that cannot read the state raises ``ConnectionError``. It never
answers ``absent`` for a state it did not read.

===========================  =====================================================
Code                         Meaning
===========================  =====================================================
``forbidden``                workspace, profile or operation outside the grants
``unsupported_operation``    not one of ``Capabilities.operations``
``unsupported_profile``      not one of ``Capabilities.profiles``
``invalid_generation``       not a positive integer
``invalid_idempotency_key``  not an accepted key
``idempotency_conflict``     the key was used with other arguments
``stale_generation``         older than the requested generation
``generation_conflict``      the generation already names another transition
``workspace_not_found``      the workspace has no environment to act on
``quota_exceeded``           the workspace is over a limit of its profile
``capacity_exhausted``       the platform has no room for the profile
===========================  =====================================================

A refusal found after acceptance answers through the operation: ``status`` is
``rejected`` or ``failed`` and ``error`` carries the code. The previous
operation of a workspace, still pending when a newer generation is accepted,
becomes ``failed`` with ``superseded``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

__all__ = ["Action", "Capabilities", "DesiredState", "ObservedState", "Operation",
           "OperationStatus", "ProviderRejected", "WorkspaceProvider", "WorkspaceStatus"]

DesiredState = Literal["absent", "running", "suspended"]
ObservedState = Literal["absent", "pending", "ready", "suspended", "failed"]
Action = Literal["ensure", "suspend", "release"]
OperationStatus = Literal["pending", "ready", "rejected", "failed"]


class ProviderRejected(ValueError):
    """A refusal; ``code`` is one of the codes of the module docstring."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class Capabilities:
    """What a provider offers.

    ``mode`` is ``"real"`` or the name of a simulation. ``operations`` names
    the methods a caller may use: ``inventory``, ``describe``, ``ensure``,
    ``suspend`` and ``operation`` always, ``create_workspace`` and ``release``
    when offered. ``applies_resources`` says that a profile changes the real
    size of a runtime. ``deletes_data`` is ``False``: no operation of this
    contract deletes the data of a workspace.
    """

    mode: str
    profiles: tuple[str, ...]
    operations: tuple[str, ...]
    profile_required: bool
    applies_resources: bool
    manages_mounts: bool
    deletes_data: bool


@dataclass(frozen=True, slots=True)
class WorkspaceStatus:
    """The state of one workspace.

    ``runtime_id`` changes when the runtime is replaced. ``runtime_ready`` says
    that the runtime answers. It says nothing about its applications:
    ``mounts_ready`` does, and is ``None`` when the provider does not know.
    """

    mode: str
    workspace_id: str
    desired_state: DesiredState
    observed_state: ObservedState
    generation: int
    observed_generation: int
    profile: str | None
    observed_profile: str | None
    operation_id: str | None
    runtime_id: str | None
    runtime_ready: bool
    mounts_ready: bool | None
    observed_resources: dict[str, int] | None


@dataclass(frozen=True, slots=True)
class Operation:
    """One accepted transition.

    ``ready`` means that the transition is complete: after a ``suspend`` or a
    ``release`` the runtime is stopped and ``runtime_id`` is ``None``.
    """

    mode: str
    operation_id: str
    workspace_id: str
    generation: int
    action: Action
    status: OperationStatus
    profile: str | None
    runtime_id: str | None
    error: str | None


class WorkspaceProvider(Protocol):
    """The port. Implement every method, or inherit the two optional ones."""

    def capabilities(self) -> Capabilities:
        """What the provider offers now."""
        ...

    def inventory(self) -> tuple[WorkspaceStatus, ...]:
        """The status of every workspace that has an environment."""
        ...

    def describe(self, workspace_id: str) -> WorkspaceStatus:
        """The status of one workspace; ``absent`` when it has no environment."""
        ...

    def ensure(
        self, workspace_id: str, profile: str, generation: int, idempotency_key: str
    ) -> Operation:
        """Converge to one runtime of size ``profile``."""
        ...

    def suspend(self, workspace_id: str, generation: int, idempotency_key: str) -> Operation:
        """Stop the runtime; its environment and its data stay."""
        ...

    def operation(self, operation_id: str) -> Operation:
        """The operation as it is now; an unknown one is ``forbidden``."""
        ...

    def create_workspace(
        self, workspace_id: str, profile: str, idempotency_key: str
    ) -> WorkspaceStatus:
        """Optional: prepare an empty environment, without a runtime, before ``ensure``.

        A provider that offers it may refuse ``ensure`` with
        ``workspace_not_found`` until it is called.
        """
        raise ProviderRejected("unsupported_operation")

    def release(self, workspace_id: str, generation: int, idempotency_key: str) -> Operation:
        """Optional: stop the runtime and give its environment back; the data stays.

        The status becomes ``absent`` and keeps its generation, so a late
        replay stays refused.
        """
        raise ProviderRejected("unsupported_operation")
