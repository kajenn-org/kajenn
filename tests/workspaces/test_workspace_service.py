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

"""What a portal gets from ``WorkspaceService``: its own workspace, checked answers, clear errors."""

from __future__ import annotations

from dataclasses import replace

import pytest

from kajenn.workspaces import Capabilities, ProviderRejected, WorkspaceService

from .fake_provider import FakePlatform, FakeProvider, PreparingProvider

A, B = "gx-a", "gx-b"


def key(name):
    return name.rjust(64, "0")


def service(platform, workspace=A, profiles=("small", "large")):
    """A service as a portal builds it for one request, on a provider just started."""
    return WorkspaceService(FakeProvider(platform), workspace, profiles)


def refusal(call, *arguments):
    with pytest.raises(ProviderRejected) as refused:
        call(*arguments)
    return refused.value.code


@pytest.fixture
def platform():
    return FakePlatform([A, B])


class TestScope:
    def test_another_workspace_is_forbidden(self, platform):
        service(platform, B).ensure(B, "small", 1, key("1"))
        platform.converge()
        theirs = platform.rows[B].operation_id
        mine = service(platform)
        assert refusal(mine.describe, B) == "forbidden"
        assert refusal(mine.ensure, B, "small", 2, key("2")) == "forbidden"
        assert refusal(mine.suspend, B, 2, key("2")) == "forbidden"
        assert refusal(mine.release, B, 2, key("2")) == "forbidden"
        assert refusal(mine.operation, theirs) == "forbidden"
        assert platform.rows[B].generation == 1

    def test_the_inventory_shows_only_the_own_workspace(self, platform):
        for workspace in (A, B):
            service(platform, workspace).ensure(workspace, "small", 1, key("1"))
        assert [row.workspace_id for row in service(platform).inventory()] == [A]

    def test_a_profile_outside_the_grants_is_forbidden(self, platform):
        assert refusal(service(platform, profiles=("small",)).ensure,
                       A, "large", 1, key("1")) == "forbidden"
        assert refusal(service(platform, profiles=("huge",)).ensure,
                       A, "huge", 1, key("1")) == "unsupported_profile"
        assert platform.rows == {}


class TestLostAnswers:
    def test_a_lost_answer_does_not_start_a_second_runtime(self, platform):
        platform.lost_answers = 1
        accepted = service(platform).ensure(A, "small", 1, key("1"))
        platform.converge()
        assert service(platform).operation(accepted.operation_id).status == "ready"
        assert platform.runtimes_started == 1

    def test_two_lost_answers_reach_the_caller_and_a_later_retry_converges(self, platform):
        platform.lost_answers = 2
        with pytest.raises(TimeoutError):
            service(platform).ensure(A, "small", 1, key("1"))
        accepted = service(platform).ensure(A, "small", 1, key("1"))
        platform.converge()
        assert (accepted.generation, platform.runtimes_started) == (1, 1)

    def test_a_late_retry_does_not_undo_a_suspend(self, platform):
        service(platform).ensure(A, "small", 1, key("1"))
        platform.converge()
        service(platform).suspend(A, 2, key("2"))
        platform.converge()
        service(platform).ensure(A, "small", 1, key("1"))
        platform.converge()
        assert service(platform).describe(A).observed_state == "suspended"

    def test_unreachable_is_not_absent(self, platform):
        platform.reachable = False
        with pytest.raises(ConnectionError):
            service(platform).describe(A)
        platform.reachable = True
        assert service(platform).describe(A).observed_state == "absent"


class TestSize:
    def test_a_plan_change_replaces_the_runtime(self, platform):
        service(platform).ensure(A, "small", 1, key("1"))
        platform.converge()
        before = service(platform).describe(A)
        service(platform).ensure(A, "large", 2, key("2"))
        between = service(platform).describe(A)
        assert (between.profile, between.observed_profile) == ("large", "small")
        platform.converge()
        after = service(platform).describe(A)
        assert after.observed_resources == {"memory_mib": 512}
        assert after.runtime_id != before.runtime_id

    def test_a_refused_plan_change_keeps_the_runtime(self):
        platform = FakePlatform([A, B], quota_mib={A: 128})
        service(platform).ensure(A, "small", 1, key("1"))
        platform.converge()
        before = service(platform).describe(A)
        assert refusal(service(platform).ensure, A, "large", 2, key("2")) == "quota_exceeded"
        assert service(platform).describe(A) == before

    def test_no_room_left(self):
        platform = FakePlatform([A, B], memory_mib=200)
        service(platform, A).ensure(A, "small", 1, key("1"))
        platform.converge()
        second = service(platform, B)
        assert refusal(second.ensure, B, "small", 1, key("1")) == "capacity_exhausted"
        assert second.describe(B).observed_state == "absent"
        service(platform, A).suspend(A, 2, key("2"))
        assert second.ensure(B, "small", 1, key("1")).status == "pending"


class TestRelease:
    def test_release_keeps_the_data_and_the_generation(self, platform):
        service(platform).ensure(A, "small", 1, key("1"))
        platform.converge()
        service(platform).release(A, 2, key("2"))
        platform.converge()
        row = service(platform).describe(A)
        assert (row.observed_state, row.generation) == ("absent", 2)
        assert service(platform).inventory() == ()
        assert platform.data[A] == "kept"
        assert service(platform).ensure(A, "small", 3, key("3")).generation == 3

    def test_an_optional_operation_not_offered(self, platform):
        assert refusal(service(platform).create_workspace,
                       A, "small", key("1")) == "unsupported_operation"


class TestCreateWorkspace:
    def test_the_environment_comes_before_the_runtime(self, platform):
        api = WorkspaceService(PreparingProvider(platform), A, ("small",))
        assert refusal(api.ensure, A, "small", 1, key("1")) == "workspace_not_found"
        row = api.create_workspace(A, "small", key("create"))
        assert (row.observed_state, row.generation) == ("absent", 0)
        assert api.ensure(A, "small", 1, key("1")).status == "pending"

    def test_it_follows_the_scope_and_the_grants(self, platform):
        api = WorkspaceService(PreparingProvider(platform), A, ("small",))
        assert refusal(api.create_workspace, B, "small", key("1")) == "forbidden"
        assert refusal(api.create_workspace, A, "large", key("1")) == "forbidden"
        assert refusal(api.create_workspace, A, "small", "bad\n") == "invalid_idempotency_key"
        assert platform.environments == {}


class Answering(FakeProvider):
    """A provider whose answers are changed before they leave."""

    status_changes: dict = {}
    operation_changes: dict = {}

    def describe(self, workspace_id):
        return replace(super().describe(workspace_id), **self.status_changes)

    def ensure(self, *arguments):
        return replace(super().ensure(*arguments), **self.operation_changes)


class TestProviderAnswers:
    @pytest.mark.parametrize("changes", [
        {"workspace_id": B}, {"mode": "dry_run"}, {"observed_generation": 1},
        {"runtime_ready": True}, {"runtime_id": "bad\n"}, {"observed_state": "sleeping"},
    ])
    def test_a_wrong_status_is_not_disclosed(self, platform, changes):
        provider = Answering(platform)
        provider.status_changes = changes
        api = WorkspaceService(provider, A, ("small",))
        assert refusal(api.describe, A) == "invalid_provider_response"

    @pytest.mark.parametrize("changes", [
        {"workspace_id": B}, {"action": "suspend"}, {"generation": 2}, {"profile": "large"},
        {"operation_id": ""}, {"status": "ready"}, {"mode": "dry_run"},
    ])
    def test_an_answer_about_something_else_is_refused(self, platform, changes):
        provider = Answering(platform)
        provider.operation_changes = changes
        api = WorkspaceService(provider, A, ("small",))
        assert refusal(api.ensure, A, "small", 1, key("1")) == "invalid_provider_response"

    @pytest.mark.parametrize("changes", [
        {"mode": "dry_run"}, {"deletes_data": True}, {"applies_resources": False},
        {"operations": ("ensure",)},
    ])
    def test_incompatible_capabilities_stop_every_call(self, platform, changes):
        class Other(FakeProvider):
            def capabilities(self) -> Capabilities:
                return replace(super().capabilities(), **changes)

        api = WorkspaceService(Other(platform), A, ("small",))
        assert refusal(api.ensure, A, "small", 1, key("1")) == "incompatible_capabilities"
        assert platform.rows == {}

    @pytest.mark.parametrize(("generation", "sent", "code"), [
        (True, key("1"), "invalid_generation"), (0, key("1"), "invalid_generation"),
        (1, "bad\n", "invalid_idempotency_key"), (1, "x" * 129, "invalid_idempotency_key"),
    ])
    def test_wrong_arguments_do_not_reach_the_provider(self, platform, generation, sent, code):
        assert refusal(service(platform).ensure, A, "small", generation, sent) == code
        assert platform.rows == {}
