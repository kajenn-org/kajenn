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

"""A provider over a dictionary: what its platform and its journal hold.

``FakePlatform`` is the durable part and outlives every ``FakeProvider`` built
on it. The test decides when a transition converges, how much room is left,
when the provider is unreachable and which answers are lost after acceptance.
"""

from __future__ import annotations

from dataclasses import replace
from threading import RLock

from kajenn.workspaces import (
    Capabilities, Operation, ProviderRejected, WorkspaceProvider, WorkspaceStatus,
)

#: Memory of each profile, in MiB.
PROFILES = {"small": 128, "large": 512}


class FakePlatform:
    """The runtimes, the journal and the faults a test asks for."""

    def __init__(self, workspaces, *, memory_mib=10_000, quota_mib=None):
        self.workspaces = tuple(workspaces)
        self.memory_mib = memory_mib
        self.quota_mib = quota_mib or {}
        self.rows: dict[str, WorkspaceStatus] = {}
        self.operations: dict[str, Operation] = {}
        self.keys: dict[tuple[str, str], tuple] = {}
        self.environments: dict[str, str] = {}
        self.data = {workspace: "kept" for workspace in workspaces}
        self.runtimes_started = 0
        self.reachable = True
        self.lost_answers = 0
        self.lock = RLock()

    def converge(self):
        """Complete the latest operation of every workspace."""
        with self.lock:
            for workspace, row in self.rows.items():
                pending = self.operations[row.operation_id]
                if pending.status != "pending":
                    continue
                starts = pending.action == "ensure"
                runtime = None
                if starts and row.runtime_id and row.observed_profile == pending.profile:
                    runtime = row.runtime_id
                elif starts:
                    self.runtimes_started += 1
                    runtime = f"pod-{self.runtimes_started}"
                state = {"ensure": "ready", "suspend": "suspended", "release": "absent"}
                self.operations[pending.operation_id] = replace(
                    pending, status="ready", runtime_id=runtime)
                self.rows[workspace] = replace(
                    row, observed_state=state[pending.action], runtime_id=runtime,
                    observed_generation=pending.generation, runtime_ready=starts,
                    observed_profile=pending.profile,
                    observed_resources={"memory_mib": PROFILES[pending.profile]}
                    if starts else None)


class FakeProvider(WorkspaceProvider):
    def __init__(self, platform):
        self.platform = platform

    def reach(self):
        if not self.platform.reachable:
            raise ConnectionError("unreachable")

    def capabilities(self):
        self.reach()
        return Capabilities(
            "real", tuple(PROFILES),
            ("inventory", "describe", "ensure", "suspend", "operation", "release"),
            True, True, False, False)

    def inventory(self):
        self.reach()
        return tuple(row for row in self.platform.rows.values()
                     if (row.desired_state, row.observed_state) != ("absent", "absent"))

    def describe(self, workspace_id):
        self.reach()
        if workspace_id not in self.platform.workspaces:
            raise ProviderRejected("forbidden")
        return self.platform.rows.get(workspace_id) or WorkspaceStatus(
            "real", workspace_id, "absent", "absent", 0, 0, None, None, None, None, False,
            None, None)

    def operation(self, operation_id):
        self.reach()
        if operation_id not in self.platform.operations:
            raise ProviderRejected("forbidden")
        return self.platform.operations[operation_id]

    def ensure(self, workspace_id, profile, generation, idempotency_key):
        if profile not in PROFILES:
            raise ProviderRejected("unsupported_profile")
        return self.accept("ensure", workspace_id, profile, generation, idempotency_key)

    def suspend(self, workspace_id, generation, idempotency_key):
        return self.accept("suspend", workspace_id, None, generation, idempotency_key)

    def release(self, workspace_id, generation, idempotency_key):
        return self.accept("release", workspace_id, None, generation, idempotency_key)

    def check_room(self, workspace_id, profile):
        platform = self.platform
        size = PROFILES[profile]
        if size > platform.quota_mib.get(workspace_id, size):
            raise ProviderRejected("quota_exceeded")
        used = sum(PROFILES[row.profile] for row in platform.rows.values()
                   if row.desired_state == "running" and row.workspace_id != workspace_id)
        if used + size > platform.memory_mib:
            raise ProviderRejected("capacity_exhausted")

    def accept(self, *transition):
        accepted = self.record(*transition)
        if self.platform.lost_answers:
            self.platform.lost_answers -= 1
            raise TimeoutError
        return accepted

    def record(self, action, workspace_id, profile, generation, key):
        platform = self.platform
        with platform.lock:
            row = self.describe(workspace_id)
            asked = (action, profile, generation)
            known = platform.keys.get((workspace_id, key))
            if known is not None:
                if known[0] != asked:
                    raise ProviderRejected("idempotency_conflict")
                return platform.operations[known[1]]
            if type(generation) is not int or generation < 1:
                raise ProviderRejected("invalid_generation")
            if generation < row.generation:
                raise ProviderRejected("stale_generation")
            latest = platform.operations.get(row.operation_id)
            if generation == row.generation:
                if (latest.action, latest.profile) != (action, profile):
                    raise ProviderRejected("generation_conflict")
                accepted = latest
            else:
                if action == "ensure":
                    self.check_room(workspace_id, profile)
                elif latest is None:
                    raise ProviderRejected("workspace_not_found")
                if latest is not None and latest.status == "pending":
                    platform.operations[latest.operation_id] = replace(
                        latest, status="failed", error="superseded")
                accepted = Operation("real", f"op-{len(platform.operations) + 1}", workspace_id,
                                     generation, action, "pending", profile, None, None)
                platform.operations[accepted.operation_id] = accepted
                desired = {"ensure": "running", "suspend": "suspended", "release": "absent"}
                platform.rows[workspace_id] = replace(
                    row, desired_state=desired[action], generation=generation,
                    profile=profile or row.profile, operation_id=accepted.operation_id)
            platform.keys[workspace_id, key] = (asked, accepted.operation_id)
            return accepted


class PreparingProvider(FakeProvider):
    """A provider that asks for ``create_workspace`` before the first ``ensure``."""

    def capabilities(self):
        offered = super().capabilities()
        return replace(offered, operations=(*offered.operations, "create_workspace"))

    def create_workspace(self, workspace_id, profile, idempotency_key):
        row = self.describe(workspace_id)
        with self.platform.lock:
            known = self.platform.environments.setdefault(workspace_id, idempotency_key)
        if known != idempotency_key:
            raise ProviderRejected("idempotency_conflict")
        return row

    def ensure(self, workspace_id, profile, generation, idempotency_key):
        if workspace_id not in self.platform.environments:
            raise ProviderRejected("workspace_not_found")
        return super().ensure(workspace_id, profile, generation, idempotency_key)
