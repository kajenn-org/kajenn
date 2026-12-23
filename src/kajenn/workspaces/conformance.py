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

"""The tests a ``WorkspaceProvider`` must pass, whatever its platform.

Subclass ``ProviderConformance`` with ``unittest.TestCase`` and give it the
three hooks. The tests use synthetic workspaces: never run them against a
platform in use. This module imports only the standard library and
``contract``::

    class MyProviderTest(ProviderConformance, unittest.TestCase):
        workspaces = ("gx-a", "gx-b")
        profile = "small"

        def setUp(self): ...
        def open_provider(self): ...
        def converge(self): ...

An optional operation is tested when the provider offers it, the isolation of
two workspaces when ``workspaces`` names two.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from typing import Any

from .contract import Operation, ProviderRejected, WorkspaceProvider

__all__ = ["ProviderConformance"]


class ProviderConformance:
    """The shared tests; the hooks and the ``unittest`` assertions come from the subclass."""

    #: One or two workspaces the provider admits.
    workspaces: tuple[str, ...]
    #: A profile the provider offers.
    profile: str
    assertEqual: Any
    assertRaises: Any
    skipTest: Any

    def open_provider(self) -> WorkspaceProvider:
        """A new provider over the same durable state: what a restart gives."""
        raise NotImplementedError

    def converge(self) -> None:
        """Let the platform complete what was accepted; nothing when it is immediate."""
        raise NotImplementedError

    def make_key(self, *parts: object) -> str:
        """A key of 64 hexadecimal characters for ``parts``."""
        return sha256(repr(parts).encode()).hexdigest()

    def open_prepared(self) -> WorkspaceProvider:
        """A provider whose workspaces have an environment, when it asks for one."""
        provider = self.open_provider()
        if "create_workspace" in provider.capabilities().operations:
            for workspace in self.workspaces:
                provider.create_workspace(
                    workspace, self.profile, self.make_key(workspace, "create"))
        return provider

    def run_ensure(self, provider: WorkspaceProvider, generation: int, workspace: str) -> Operation:
        """``ensure`` for ``generation``, converged and read again."""
        accepted = provider.ensure(
            workspace, self.profile, generation, self.make_key(workspace, "ensure", generation))
        self.converge()
        return provider.operation(accepted.operation_id)

    def run_suspend(self, provider: WorkspaceProvider, generation: int, workspace: str) -> Operation:
        """``suspend`` for ``generation``, converged and read again."""
        accepted = provider.suspend(
            workspace, generation, self.make_key(workspace, "suspend", generation))
        self.converge()
        return provider.operation(accepted.operation_id)

    def check_refused(self, code: str, call: Any, *arguments: Any) -> None:
        """``call`` raises ``ProviderRejected`` with ``code``."""
        with self.assertRaises(ProviderRejected) as refused:
            call(*arguments)
        self.assertEqual(refused.exception.code, code)

    def test_capabilities(self) -> None:
        offered = self.open_provider().capabilities()
        required = {"inventory", "describe", "ensure", "suspend", "operation"}
        self.assertEqual(required - set(offered.operations), set())
        self.assertEqual(self.profile in offered.profiles, True)
        self.assertEqual(offered.deletes_data, False)

    def test_a_workspace_never_asked_for_is_absent(self) -> None:
        row = self.open_provider().describe(self.workspaces[0])
        self.assertEqual((row.desired_state, row.observed_state), ("absent", "absent"))
        self.assertEqual((row.generation, row.runtime_id, row.runtime_ready), (0, None, False))

    def test_ensure_suspend_and_resume(self) -> None:
        workspace, provider = self.workspaces[0], self.open_prepared()
        started = self.run_ensure(provider, 1, workspace)
        self.assertEqual((started.status, started.action), ("ready", "ensure"))
        row = provider.describe(workspace)
        self.assertEqual((row.observed_state, row.runtime_ready), ("ready", True))
        self.assertEqual((row.generation, row.observed_generation), (1, 1))
        self.assertEqual(row.runtime_id, started.runtime_id)
        stopped = self.run_suspend(provider, 2, workspace)
        self.assertEqual((stopped.status, stopped.runtime_id), ("ready", None))
        row = provider.describe(workspace)
        self.assertEqual((row.observed_state, row.runtime_ready), ("suspended", False))
        resumed = self.run_ensure(provider, 3, workspace)
        self.assertEqual(resumed.status, "ready")
        self.assertEqual(resumed.operation_id != started.operation_id, True)

    def test_a_retry_after_a_restart_is_the_same_operation(self) -> None:
        workspace = self.workspaces[0]
        arguments = (workspace, self.profile, 1, self.make_key("retry"))
        first = self.open_prepared().ensure(*arguments)
        again = self.open_provider().ensure(*arguments)
        self.assertEqual(again.operation_id, first.operation_id)
        self.assertEqual(self.open_provider().describe(workspace).generation, 1)

    def test_simultaneous_requests_are_one_operation(self) -> None:
        provider = self.open_prepared()
        arguments = (self.workspaces[0], self.profile, 1, self.make_key("together"))
        with ThreadPoolExecutor(8) as pool:
            accepted = list(pool.map(lambda _: provider.ensure(*arguments), range(16)))
        self.assertEqual(len({one.operation_id for one in accepted}), 1)

    def test_a_replay_does_not_undo_a_suspend(self) -> None:
        workspace, provider = self.workspaces[0], self.open_prepared()
        arguments = (workspace, self.profile, 1, self.make_key("late"))
        first = provider.ensure(*arguments)
        self.run_suspend(provider, 2, workspace)
        self.assertEqual(provider.ensure(*arguments).operation_id, first.operation_id)
        self.converge()
        self.assertEqual(provider.describe(workspace).observed_state, "suspended")

    def test_conflicts(self) -> None:
        workspace, provider = self.workspaces[0], self.open_prepared()
        key = self.make_key("used")
        provider.ensure(workspace, self.profile, 2, key)
        self.converge()
        self.check_refused("idempotency_conflict", provider.suspend, workspace, 3, key)
        self.check_refused("stale_generation", provider.ensure,
                           workspace, self.profile, 1, self.make_key("old"))
        self.check_refused("generation_conflict", provider.suspend,
                           workspace, 2, self.make_key("same"))
        self.assertEqual(provider.describe(workspace).generation, 2)

    def test_refusals(self) -> None:
        workspace, provider = self.workspaces[0], self.open_prepared()
        self.check_refused("unsupported_profile", provider.ensure,
                           workspace, "no-such-profile", 1, self.make_key("profile"))
        self.check_refused("invalid_generation", provider.ensure,
                           workspace, self.profile, 0, self.make_key("zero"))
        self.check_refused("forbidden", provider.describe, "not-admitted")
        self.check_refused("forbidden", provider.operation, "op-" + "f" * 32)
        self.assertEqual(provider.describe(workspace).generation, 0)

    def test_two_workspaces_are_isolated(self) -> None:
        if len(self.workspaces) < 2:
            self.skipTest("the provider admits one workspace")
        (one, two), provider = self.workspaces[:2], self.open_prepared()
        first, second = (self.run_ensure(provider, 1, workspace) for workspace in (one, two))
        self.assertEqual(first.runtime_id != second.runtime_id, True)
        self.run_suspend(provider, 2, one)
        self.assertEqual(provider.describe(one).observed_state, "suspended")
        self.assertEqual(provider.describe(two).runtime_id, second.runtime_id)
        rows = {row.workspace_id: row.generation for row in provider.inventory()}
        self.assertEqual(rows, {one: 2, two: 1})

    def test_create_workspace(self) -> None:
        provider, workspace = self.open_provider(), self.workspaces[0]
        if "create_workspace" not in provider.capabilities().operations:
            self.skipTest("not offered")
        arguments = (workspace, self.profile, self.make_key("create"))
        row = provider.create_workspace(*arguments)
        self.assertEqual((row.observed_state, row.generation), ("absent", 0))
        self.assertEqual(self.open_provider().create_workspace(*arguments), row)
        self.check_refused("idempotency_conflict", provider.create_workspace,
                           workspace, self.profile, self.make_key("another"))

    def test_release(self) -> None:
        provider, workspace = self.open_prepared(), self.workspaces[0]
        if "release" not in provider.capabilities().operations:
            self.skipTest("not offered")
        self.run_ensure(provider, 1, workspace)
        accepted = provider.release(workspace, 2, self.make_key("release"))
        self.converge()
        released = provider.operation(accepted.operation_id)
        self.assertEqual((released.status, released.runtime_id), ("ready", None))
        row = provider.describe(workspace)
        self.assertEqual((row.desired_state, row.observed_state), ("absent", "absent"))
        self.assertEqual(row.generation, 2)
        self.check_refused("stale_generation", provider.ensure,
                           workspace, self.profile, 1, self.make_key("after release"))
