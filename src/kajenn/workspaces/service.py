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

"""The checks between a portal and a ``WorkspaceProvider``.

A ``WorkspaceService`` acts for one workspace with the profiles its
subscription grants. It keeps no state: build one for each request, with the
grants just read. The provider owns the durable history, so a restart of the
portal loses nothing.

Boundary: what the provider answers comes from another process. An answer that
breaks the contract, or that names another workspace, raises
``ProviderRejected("invalid_provider_response")`` and discloses nothing.

The calls block: run them on a pool thread, where kajenn already runs a sync
route.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, get_args

from .contract import (
    Action, Capabilities, DesiredState, ObservedState, Operation, OperationStatus,
    ProviderRejected, WorkspaceProvider, WorkspaceStatus,
)

__all__ = ["WorkspaceService"]

#: The operations every provider offers.
REQUIRED_OPERATIONS = frozenset({"inventory", "describe", "ensure", "suspend", "operation"})

#: The shape of the identifiers and of the keys that cross the port.
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}")


class WorkspaceService:
    """The provider as one authorized workspace may use it.

    ``workspace_id`` and ``profiles`` come from the server that authorized the
    user, never from the request. ``expected_mode`` refuses a simulation where
    a real provider is expected, and the reverse.
    """

    def __init__(
        self, provider: WorkspaceProvider, workspace_id: str, profiles: tuple[str, ...],
        *, expected_mode: str = "real",
    ) -> None:
        self.require(self.is_identifier(workspace_id), "forbidden")
        self.provider = provider
        self.workspace_id = workspace_id
        self.profiles = profiles
        self.expected_mode = expected_mode

    def require(self, condition: bool, code: str = "invalid_provider_response") -> None:
        """Raise ``ProviderRejected(code)`` unless ``condition`` holds."""
        if not condition:
            raise ProviderRejected(code)

    def is_identifier(self, value: object) -> bool:
        """Whether ``value`` is a string of the ``IDENTIFIER`` shape."""
        return isinstance(value, str) and IDENTIFIER.fullmatch(value) is not None

    def capabilities(self) -> Capabilities:
        """What the provider offers; ``incompatible_capabilities`` when it cannot be used."""
        offered = self.provider.capabilities()
        self.require(isinstance(offered, Capabilities))
        self.require(
            offered.mode == self.expected_mode
            and REQUIRED_OPERATIONS <= set(offered.operations)
            and offered.deletes_data is False
            and (offered.mode != "real" or offered.applies_resources is True),
            "incompatible_capabilities")
        return offered

    def inventory(self) -> tuple[WorkspaceStatus, ...]:
        """The status of this workspace when it has an environment, else nothing."""
        self.capabilities()
        rows = self.provider.inventory()
        self.require(isinstance(rows, tuple)
                     and all(isinstance(row, WorkspaceStatus) for row in rows))
        own = tuple(row for row in rows if row.workspace_id == self.workspace_id)
        self.require(len(own) <= 1)
        return tuple(self.checked_status(row) for row in own)

    def describe(self, workspace_id: str) -> WorkspaceStatus:
        """The status of this workspace."""
        self.require_scope(workspace_id)
        self.capabilities()
        return self.checked_status(self.provider.describe(self.workspace_id))

    def operation(self, operation_id: str) -> Operation:
        """An operation of this workspace; one of another workspace is ``forbidden``."""
        self.require(self.is_identifier(operation_id), "forbidden")
        self.capabilities()
        found = self.provider.operation(operation_id)
        self.require(isinstance(found, Operation))
        self.require(found.workspace_id == self.workspace_id, "forbidden")
        self.require(found.operation_id == operation_id)
        return self.checked_operation(found)

    def ensure(
        self, workspace_id: str, profile: str, generation: int, idempotency_key: str
    ) -> Operation:
        """Converge to one runtime of size ``profile``, which must be granted and offered."""
        self.require_scope(workspace_id)
        self.require_profile(profile)
        return self.submit("ensure", profile, generation, idempotency_key)

    def suspend(self, workspace_id: str, generation: int, idempotency_key: str) -> Operation:
        """Stop the runtime; its environment and its data stay."""
        self.require_scope(workspace_id)
        return self.submit("suspend", None, generation, idempotency_key)

    def release(self, workspace_id: str, generation: int, idempotency_key: str) -> Operation:
        """Give the environment back; the data stays. Only where the provider offers it."""
        self.require_scope(workspace_id)
        self.require_offered("release")
        return self.submit("release", None, generation, idempotency_key)

    def create_workspace(
        self, workspace_id: str, profile: str, idempotency_key: str
    ) -> WorkspaceStatus:
        """Prepare the empty environment. Only where the provider offers it."""
        self.require_scope(workspace_id)
        self.require_profile(profile)
        self.require_offered("create_workspace")
        self.require(self.is_identifier(idempotency_key), "invalid_idempotency_key")
        return self.checked_status(self.answer_of(
            lambda: self.provider.create_workspace(self.workspace_id, profile, idempotency_key)))

    def require_scope(self, workspace_id: str) -> None:
        """Refuse every workspace but this one."""
        self.require(workspace_id == self.workspace_id, "forbidden")

    def require_profile(self, profile: str) -> None:
        """Refuse a profile that is not granted, then one that is not offered."""
        self.require(profile in self.profiles, "forbidden")
        self.require(profile in self.capabilities().profiles, "unsupported_profile")

    def require_offered(self, operation: str) -> None:
        """Refuse an optional operation that the provider does not offer."""
        self.require(operation in self.capabilities().operations, "unsupported_operation")

    def submit(
        self, action: Action, profile: str | None, generation: int, idempotency_key: str
    ) -> Operation:
        """Send one transition and check that the answer is about it."""
        self.require(type(generation) is int and generation > 0, "invalid_generation")
        self.require(self.is_identifier(idempotency_key), "invalid_idempotency_key")
        self.capabilities()
        arguments = ((self.workspace_id, profile) if action == "ensure"
                     else (self.workspace_id,))
        accepted = self.answer_of(
            lambda: getattr(self.provider, action)(*arguments, generation, idempotency_key))
        answered = self.checked_operation(accepted)
        self.require((answered.action, answered.generation) == (action, generation)
                     and (action != "ensure" or answered.profile == profile))
        return answered

    def answer_of(self, call: Callable[[], Any]) -> Any:
        """The answer of ``call``, sent a second time when the first result is unknown."""
        try:
            return call()
        except (ConnectionError, TimeoutError):
            return call()

    def checked_status(self, row: WorkspaceStatus) -> WorkspaceStatus:
        """``row`` when it is a consistent status of this workspace."""
        self.require(isinstance(row, WorkspaceStatus))
        self.require(
            row.mode == self.expected_mode
            and row.workspace_id == self.workspace_id
            and row.desired_state in get_args(DesiredState)
            and row.observed_state in get_args(ObservedState)
            and type(row.generation) is int and type(row.observed_generation) is int
            and 0 <= row.observed_generation <= row.generation
            and (row.generation == 0 or row.operation_id is not None)
            and all(value is None or self.is_identifier(value) for value in (
                row.profile, row.observed_profile, row.operation_id, row.runtime_id))
            and type(row.runtime_ready) is bool
            and row.mounts_ready in (None, True, False)
            and (not row.runtime_ready
                 or (row.observed_state == "ready" and row.runtime_id is not None)))
        return row

    def checked_operation(self, found: Operation) -> Operation:
        """``found`` when it is a consistent operation of this workspace."""
        self.require(isinstance(found, Operation))
        self.require(
            found.mode == self.expected_mode
            and found.workspace_id == self.workspace_id
            and self.is_identifier(found.operation_id)
            and found.action in get_args(Action)
            and found.status in get_args(OperationStatus)
            and type(found.generation) is int and found.generation > 0
            and (found.runtime_id is None or self.is_identifier(found.runtime_id))
            and (found.status != "ready"
                 or (found.action == "ensure") == (found.runtime_id is not None)))
        return found
