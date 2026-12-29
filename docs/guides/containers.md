# Applications in containers

A platform such as Docker Compose or Kubernetes can start the container of an
application. The server starts nothing: it waits for the process of the
application, and admits it when it presents the right credential. Kajenn does
not depend on a platform.

The server keeps the browser side: HTTP, sessions, login and the mounts. The
application container has no public port. It calls the server.

Use [`spawner="subprocess"`](applications.md) when the server itself can start
the process on its own machine. One server can host the two kinds together.

## The recipe

```{literalinclude} ../../tests/kubernetes/config.py
:language: python
:start-after: from __future__ import annotations
```

- `spawner="prepared"` says that a platform starts the process.
- `worker_credential` is the credential that admits it. It is required, and
  valid only with `spawner="prepared"`. Write it with a resolver, for example
  `FileResolver` or `EnvResolver`.
- `app_class` as text lets the server work without the package of the
  application. `code` and `mount` are then required.
- `kbus(address=...)` needs `wss://` when the two containers are on a network.

The credential stays in the server. The configuration that the application
receives does not contain it.

A wrong declaration disables that application alone. The log of the server has
the reason.

`environment_names` has no effect here: the platform gives the variables. When
the configuration of the application uses an `EnvResolver`, set that variable
in the application container too.

## The image of the application

The image contains kajenn and the package of the application:

```dockerfile
FROM python:3.15-slim
RUN pip install --no-cache-dir kajenn shop-package \
    && useradd --uid 10002 --create-home shop
USER shop
ENTRYPOINT ["python", "-P", "-m", "kajenn.remote"]
```

It can have another version of Python than the server. The two versions of
kajenn can differ when they speak the same protocol. The server refuses another
protocol before it sends the configuration, and writes both versions in its log.

Kajenn 0.11.0 uses remote protocol 2. Upgrade the primary and the worker
together. A worker running protocol 1 cannot serve a protocol 2 primary.
The KBus wire version is independent of this check.

The platform adds `--wait` to the command. With it the process waits for its server without a limit. Until the server
admits it, the process does not import the application.

## The variables of the application container

| Variable | Content |
| --- | --- |
| `KAJENN_KBUS_PARENT` | `wss://<code>@<host>:<port>/<path>`, without the credential |
| `KAJENN_WORKER_CREDENTIAL_FILE` | the path of the file with the credential |
| `KAJENN_KBUS_OPTIONS` | optional JSON: `cafile` for a private authority, and `limits` |
| `KAJENN_WORKER_PROBE_PORT` | optional: the port of `/live` and `/ready` |
| `KAJENN_WORKER_STARTUP_TIMEOUT` | optional: the seconds that the start can take, 300 when missing |

When the recipe changes a limit in `server.kbus`, write the same value in
`limits`: `{"cafile": "/certs/ca.pem", "limits": {"max_frame": 33554432}}`.

## What the platform must do

- Run one container for each application. A second one waits, and enters when the
  first one leaves.
- Start the container again always, also after exit code 0. A process that loses
  its server ends, and a new one waits for the server.
- Mount the credential as a folder, one copy for each side.
- Make the certificate readable for the user of the container.
- Let the application reach the kbus port before the site is open to the public.
  `/readyz` of the server does not wait for the applications. Do not add a
  check that does: the server and the application would wait for each other.

## Docker Compose

```{literalinclude} ../../tests/containers/compose/compose.yaml
:language: yaml
```

Docker does not replace a container that is running but blocked. It only marks
it as `unhealthy` when it has a health check. Use Kubernetes when you need that.

## Kubernetes

The Deployment of the application:

```{literalinclude} ../../tests/kubernetes/application.yaml
:language: yaml
```

The server:

```{literalinclude} ../../tests/kubernetes/server.yaml
:language: yaml
```

- **`strategy: Recreate` is necessary.** With the default strategy Kubernetes
  stops the old pod only when the new one is ready. The new one cannot be ready
  while the old one serves.
- **Do not use `subPath` for the credential.** Kubernetes does not update such a
  mount. See [the Kubernetes documentation](https://kubernetes.io/docs/concepts/configuration/secret/#using-secrets-as-files-from-a-pod).
- **Do not add a `startupProbe`.** The process can wait for its server for a
  long time.
- **Do not publish the probe port.** It needs no Service and no Ingress.
- A blocked process does not end at SIGTERM. Kubernetes kills it after
  `terminationGracePeriodSeconds`, which is 30 when missing. In our tests the
  application came back about one minute after the block.

## The probes

A thread of the process answers, also while the application blocks the event
loop. The answers have no body.

| State of the process | `/live` | `/ready` |
| --- | --- | --- |
| It waits for the server or for a valid credential | 200 | 503 |
| It starts the application | 200 | 503 |
| It serves | 200 | 200 |
| The event loop is blocked for more than 15 seconds | 503 | 503 |
| The start is longer than `KAJENN_WORKER_STARTUP_TIMEOUT` | 503 | 503 |
| It ends | 200 | 503 |

The wait for the server is not part of the start.

## Change the credential

Write the new value in the two copies, in any order. The server reads its copy
every 10 seconds.

1. When the value of the server changes, the server disconnects the process that
   entered with the old one. The requests in progress end.
2. The platform starts the container again.
3. The process reads its file at each attempt. It enters when the two copies are
   equal. The pause between two attempts is 30 seconds at most.

These steps are for a process that serves. A process that is still in its
`on_startup` loses its connection too, but it does not start again: it enters
with the new value when `on_startup` ends.

The mount answers 503 in the meantime. The other applications do not notice.
Kubernetes writes a changed Secret in the containers after some time, often
about one minute: the interruption can last that long.

When the server finds no usable credential, it waits for 60 seconds. Then it
disconnects the process and admits none. When the credential is back, the
application comes back.

## Slow and failed starts

- When `on_startup` raises, the process tells the server and ends with code 1.
  The platform starts it again. A database that was down is thus tried again.
- An `on_startup` that blocks the event loop does not answer the server, which
  closes the connection after about 40 seconds. The process enters again when
  `on_startup` ends, and does not run it a second time. It tries for 30 seconds,
  then it ends.
- After such a block, a call to the server inside the same `on_startup` fails.
  Use `await asyncio.to_thread(...)` for long blocking work.
- A process that receives SIGTERM during `on_startup` ends when `on_startup`
  does. It does not serve.
- Code in C that keeps the GIL also stops the thread of the probes. After about
  15 seconds without an answer Kubernetes starts the container again.

## Disable and remove

`/_server/applications/disable` closes the mount. A restart of the container
does not open it again: only `enable` does.

`/_server/applications/remove` disconnects the process and refuses the next
ones. The answer contains `"until": "server_restart"`: the application is still
in the recipe. To remove it for good, remove it from the recipe and remove its
container from the platform.

## Restart one child process

Use an identity with `SERVER_ADMIN`. In `GET /_server/applications/list`, a row
with `can_restart: true` identifies an enabled child started by this server
and still connected. Record its `pid`. The server never restarts a local app,
`_server`, `_auth` or a platform-managed `prepared` worker. An inventory-only
identity granted access to the list receives `can_restart: false` and a null
`pid`. It cannot issue a restart.

Send `POST /_server/applications/restart` with JSON `{"code":"billing"}`
or call the MCP tool `applications.restart` with the same argument. Browser
sessions follow the origin checks used for interactive login. A response of
`{"code":"billing","state":"restarting"}` acknowledges scheduling. Open
connections to this child drop. Check for a new PID and `can_restart: true`
before reporting success. The mount stays registered and can return 503
until the replacement joins. If it fails to start, check the server log
before taking recovery action.

An unknown code returns 404, a local or reserved application 400, an
ineligible worker or a duplicate during replacement 409, and failure to
schedule 503. A rejected request leaves the current child in place.

## Metrics

`kajenn_prepared_process_losses_total` in `/_server/metrics` counts the
processes that the server lost, by `application` and `cause`:

| Cause | Meaning |
| --- | --- |
| `lost` | the connection closed |
| `unresponsive` | the process did not confirm a revoked credential |
| `credential_changed` | the server has a new credential |
| `credential_missing` | the server has had no usable credential for 60 seconds |
