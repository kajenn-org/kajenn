# Workspaces

A portal can give each workspace its own Kajenn runtime. `kajenn.workspaces`
contains the two parts that do not depend on a platform:

- the contract with the provider that creates, resizes and stops the runtime;
- the mount of the approved applications on the server inside that runtime.

Kajenn contains no provider. The provider of a platform keeps its credentials
and its object definitions in its own package.

## Ask for a runtime

The portal authenticates the user, authorizes the workspace and reads the
subscription. Then it builds a `WorkspaceService` with the granted profiles.
The service has no state: build one for each request.

```python
from kajenn.workspaces import WorkspaceService


def start_workspace(provider, workspace_id, granted_profiles, generation, key):
    service = WorkspaceService(provider, workspace_id, granted_profiles)
    accepted = service.ensure(workspace_id, granted_profiles[0], generation, key)
    return service.operation(accepted.operation_id)
```

The calls block. Use them in a synchronous route, which Kajenn runs on a pool
thread.

- **Generation**: a positive integer, greater for each new transition. Use a
  newer `ensure` to resume after `suspend`, or to change the profile.
- **Key**: after a timeout, send the same arguments with the same key. The
  provider answers with the same operation.
- **Refusal**: `ProviderRejected.code` says why, and nothing changed.
- **Unknown result**: `ConnectionError` or `TimeoutError`. The state is not
  `absent`. Read it again before you decide.

| Call | Runtime | Environment | Data |
| --- | --- | --- | --- |
| `suspend` | stopped | stays | stays |
| `release` | stopped | given back | stays |

No call of the contract deletes data. `release` and `create_workspace` are
optional: read `capabilities().operations` first.

## Write a provider

Implement every method of `WorkspaceProvider`, or inherit it to get the
refusal of the optional ones. Keep keys, operations and generations in durable
storage. Then run the shared tests on synthetic workspaces:

```python
import unittest

from kajenn.workspaces.conformance import ProviderConformance


class MyProviderTest(ProviderConformance, unittest.TestCase):
    workspaces = ("test-a", "test-b")
    profile = "small"

    def open_provider(self):
        ...  # a new provider over the same durable state

    def converge(self):
        ...  # let the platform complete the accepted operations
```

## Serve the approved applications

Inside the runtime, `WorkspaceMounts` works on the running server. Build one
instance per server, and call `restore` first:

```python
from kajenn.workspaces import ApprovedRevision, RevisionStore, WorkspaceMounts


async def open_workspace(server):
    mounts = WorkspaceMounts(server, RevisionStore(server.storage.node("site:approved.json")))
    failures = await mounts.restore()
    return mounts, failures


async def publish_shop(mounts):
    await mounts.publish(ApprovedRevision(
        application="shop", revision="r2", app_class="shop_package.app:Shop", probe="check"))
```

`publish` mounts the revision, waits for it and calls its probe route. Only
then does it store the revision, move the route and remove the previous one.
When a step fails, the previous revision continues to serve.

- `route_list` gives the code that serves each application. Forward public
  traffic only to that code. The mount of a revision answers before its probe
  passes, so do not publish the mounts of the server directly.
- `mounts_ready` is separate from the readiness of the runtime. It is true
  when every approved application is served.
- The store holds approved revisions only. Put its file on a storage that
  survives the runtime.
- The class of a revision is trusted code, already installed in the runtime.
- `publish` removes the previous revision immediately. An application in its
  own process stops with its open requests and its WebSockets.
