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

"""One runtime per workspace: the provider port and the workspace's applications.

- ``contract`` — ``WorkspaceProvider`` and the values that cross it.
- ``service`` — ``WorkspaceService``, the checks a portal puts in front of it.
- ``mounts`` — ``WorkspaceMounts``, which mounts the approved applications on
  the Kajenn server of the workspace and restores them after a replacement.
- ``conformance`` — ``ProviderConformance``, the tests a provider must pass.

Kajenn contains no provider: the one of a platform, with its credentials,
lives in its own package.
"""

from .contract import (
    Capabilities, Operation, ProviderRejected, WorkspaceProvider, WorkspaceStatus,
)
from .mounts import ApprovedRevision, MountFailed, RevisionStore, WorkspaceMounts
from .service import WorkspaceService

__all__ = ["ApprovedRevision", "Capabilities", "MountFailed", "Operation", "ProviderRejected",
           "RevisionStore", "WorkspaceMounts", "WorkspaceProvider", "WorkspaceService",
           "WorkspaceStatus"]
