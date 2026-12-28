# Architecture overview

kajenn receives a request, selects an application and sends its response.
The server also owns the resources shared by those applications: configuration,
storage, sessions, authentication and background work.

This page follows those responsibilities one at a time. Start with the request
path; the remaining sections explain the supporting services. For exact classes
and modules, use the [source map](#source-map) at the end.

## Core principles

- **State belongs to a server instance.** Each instance owns its resources;
  shutdown releases active tasks, threads and connections.
- **Configuration describes the deployment.** Recipes select settings and
  backends without changing the application's structure.
- **Resources are created when needed.** Expensive services such as the thread
  pool and task manager are initialized on first use.
- **Routes are established when an application is built.** The route tree
  describes the application; it is not a registry of changing runtime state.
- **Capabilities compose.** Applications extend base classes; server mixins
  contribute services such as authentication, storage and tasks.

(a-the-request-path)=
## The request path

uvicorn handles the network connection and calls the kajenn server as an ASGI
application. kajenn applies HTTP middleware, chooses the mounted application
and calls its handler. The response travels back through the middleware.

```mermaid
flowchart TD
    client["Client and uvicorn"] --> middleware["HTTP middleware"]
    middleware --> app["Choose application and route"]
    app --> response["Handler and response"]
```

### What the middleware does

Middleware wraps the dispatch. Lower priority numbers run on the outside of
the chain, so error handling can also catch failures from the inner stages.

| Stage | Priority | Responsibility | Activation |
| --- | --- | --- | --- |
| Security headers | 50 | Add the security headers a response lacks | Enabled by default |
| Errors | 100 | Turn HTTP errors into responses | Enabled by default |
| Logging | 200 | Record requests | Opt-in |
| CORS | 300 | Apply cross-origin policy | Opt-in |
| Session | 400 | Attach the session | Session capability |

This chain applies to HTTP requests. WebSocket and lifespan events have their
own paths through the server.

### How the application is selected

After middleware, core dispatch checks whether the server is running. Otherwise it returns **503**
with a Retry-After header, without registering new work. Middleware that
answers directly can respond before this gate.

For an ordinary path, dispatch starts with its first segment:

```mermaid
flowchart TD
    path["First path segment"] --> match{"Mount match?"}
    match -->|Yes| mounted["Mounted<br/>app"]
    match -->|No| fallback["Root or<br/>fallback"]
```

| Case | Result |
| --- | --- |
| A segment matches a mount | Dispatch to that application with the mount segment removed |
| No mount matches, but a root application exists | Dispatch to the root application |
| The path is `/`, with a default application and no root application | Redirect to the default mount with 307 |
| No application can handle the path | Return 404 |
| A well-known path is requested (`/.well-known/...`, `/robots.txt`, `/favicon.ico`, `/healthz`, `/livez`, `/readyz`) | Dispatch to the application that declares it in `well_known`, else to the one giving it in `default_well_known`, else return 404 "unimplemented well-known URL" ([guide](../guides/hidden-paths.md)) |
| Another hidden, dotted segment is requested | Return 404 |

Once selected, a routed application builds the request and calls the decorated
handler. Its result becomes a normal or streaming response. The request registry
tracks the dispatch until it finishes, allowing shutdown to wait for active work.

See the [application](../guides/applications.md) and
[middleware](../guides/middleware.md) guides for configuration and examples.

(b-lifespan-and-shutdown)=
## Startup and shutdown

Startup prepares the shared services before applications begin serving requests.
Each application then runs its startup hook in a task of its own, and answers 503
until that hook returns.

```mermaid
flowchart TD
    prepare["Restore sessions, start tasks, open databases"] --> hooks["Start each application in its own task"]
    prepare --> ready["Signal startup complete"]
    hooks --> enabled["Enable each application when its hook returns"]
```

Shutdown reverses that progression. The first termination signal changes the
server state immediately, so it refuses new work during the graceful shutdown
window.

```mermaid
flowchart TD
    stop["Refuse new work and close listeners"] --> drain["Drain active requests"]
    drain --> apps["Stop applications in reverse order"]
    apps --> release["Stop tasks, save sessions, release pool"]
```

There are two waiting stages: uvicorn's configured graceful timeout and the
lifespan request drain, bounded at 10 seconds. A failing shutdown hook is logged
and later hooks still run. A failing startup hook leaves its application
disabled. A database handler that does not open stops the startup and reports the
failure to uvicorn.

The task and session capabilities wrap the lifespan protocol. They prepare
before application startup and clean up after the protocol completes. The
thread pool is released last. See [lifecycle](../guides/lifecycle.md).

(c-configuration)=
## Configuration

A Python recipe builds a configuration tree. The server reads that tree to
assemble its capabilities and applications.

```mermaid
flowchart TD
    defaults["Package and optional host defaults"] --> recipe["Site recipe overrides"]
    recipe --> tree["Configuration tree"]
    tree --> server["Server and applications"]
```

Two kinds of precedence are involved:

- **Recipe layers:** package defaults, optional host configuration, then the
  site recipe. Later layers override individual attributes.
- **Value reads:** an explicit value, then the grammar default, then a
  call-site default. If none exists, the read raises a missing-path error.

Explicit constructor arguments override configured arguments when the server
is built, one complete argument at a time. They do not rewrite a supplied
recipe. Even a server built using only constructor arguments has a configuration
handler: those arguments are translated into a shortcut recipe.

Applications read relative to their own section of the same tree. Start with
[Configuration is part of the application](../configuration.md) for the rationale
and a complete example; the [configuration guide](../guides/configuration.md)
explains loading, defaults and overrides.

(d-sessions-and-authentication)=
## Sessions and authentication

A session reconnects requests from the same client. Authentication determines
which identity, if any, is making the request. Session middleware runs first so
authentication can use the session when no authorization header is supplied.

```mermaid
flowchart TD
    session["Reconnect or create session"] --> identity["Resolve identity"]
    identity --> rule["Apply the route's access rule"]
    rule --> result["Serve request or deny access"]
```

| Credentials supplied | Identity used |
| --- | --- |
| Valid Authorization header | Identity returned by the authentication application |
| Invalid Authorization header | Reject with 401; do not fall back to the session |
| No Authorization header | Session identity, or no identity |

The session middleware sets a cookie when it creates the session, and a new one
when a login changes the identity: the session keeps its id, the cookie token is
replaced. Server-side
expiry slides with activity; the cookie's lifetime is fixed when issued and is
24 times the session TTL.

The authentication capability asks the authentication application, mounted
with code `_auth`, for the identity of a credential and of a session, and caches
the answers. The application keeps users, groups, tags and tokens in one store
over server storage. A server without it authenticates nobody. Routes apply
their own access rules; denied access produces 401 or 403 as appropriate.

See [sessions](../guides/sessions.md) and
[authentication](../guides/authentication.md) for setup and policy.

(e-websocket-and-the-wsx-envelope)=
## WebSocket and WSX

A WebSocket remains open for multiple messages. An application can own the raw
protocol, or use kajenn's WSX connection to route messages to application handlers.
The following flow describes WSX.

### Establish the connection

```mermaid
flowchart TD
    checks["Check server state and Origin"] --> accept["Accept connection"]
    accept --> session["Validate application and identity"]
    session --> ready["Register with session context"]
```

| Handshake condition | Outcome |
| --- | --- |
| Server is not running, or Origin is disallowed | Refuse before accepting |
| Unknown home application, missing required cookie or rejected credentials | Accept, then close with code 1008 |
| Checks succeed | Keep the connection and its session context |

### Dispatch messages

```mermaid
flowchart TD
    message["WSX message"] --> decode["Decode envelope"]
    decode --> route["Dispatch to an application route"]
    route --> reply["Reply when a request ID is present"]
```

A WSX message starts with `WSX://`, followed by JSON. The envelope carries a
path, an optional request ID and a payload. The payload remains serialized while
routing; application dispatch uses a synthetic HTTP scope with method `WSK`.

Malformed messages are logged and dropped. Ping messages are answered directly.
Messages without an ID are events and receive no reply. By default, a connection
serves at most 16 messages concurrently; the WebSocket configuration can change
that limit.

HTTP middleware runs neither at the handshake nor for each message. Session and
identity are established at the handshake and carried with subsequent messages.
A page can bind its ID to a live socket so the server can send it messages.
See the [WebSocket guide](../guides/websockets.md) for the raw protocol option,
message format and runnable clients.

(f-the-kbus-between-processes)=
## Communication between processes

The KajennBus lets an application endpoint run in another process. The core
provides both the communication and the launch of the process
(`kajenn.spawner.SubprocessSpawner`).

```mermaid
flowchart TD
    dispatcher["kbus.Dispatcher"] <--> server["Member<br/>server"]
    dispatcher <-->|"Socket"| remote["Member<br/>of an external application"]
```

The transport is the [`kbus` library](https://github.com/kajenn-org/kajenn-kbus).
When a server declares an application with `spawner=`, its lifespan starts a
`kbus.Dispatcher` on the `server.kbus` address, a unix socket in a private
directory when none is configured. An in-process member named `server` joins
it. Each external process connects a `kbus.Member` named after its code, asks
the server for its configuration, starts its application and then calls
`server.joined`. That process is `python -m kajenn.remote`: it has no HTTP
listener, no middleware and no session store, and it hosts one application over
a `RemoteParent`. With `spawner="prepared"` a platform starts that process, for
example [in a container](../guides/containers.md).

`KBusMixin` gives the server `kbus_call(path, data)` and `kbus_post(path, data)`:
the route at `path` is served through the same demux an HTTP request takes,
with the data crossing as TYTX JSON bytes. `serve_kbus_message` is the one
place a message becomes an ASGI scope; `serve_kbus_call` is the handler of the
`server` member.

A remote application forwards HTTP calls to its process through this
KajennBus. The request travels as an HTTP record; the answer travels back as a
stream, one message per body the application sends. Only a `WSK` request is
buffered, through a buffered ASGI endpoint. Payload
handling and transport limits belong in the
[KajennBus protocol reference](../design/kbus-protocol.md).

(g-tasks)=
## Background tasks

The task manager coordinates pending work, scheduled work and execution. It is
created on first access, after server storage is available.

```mermaid
flowchart TD
    schedule["Scheduled or submitted work"] --> spool["Pending task spool"]
    spool --> executor["Local executor"]
    executor --> progress["Results and progress events"]
```

| Component | Responsibility |
| --- | --- |
| Spool and task store | Persist pending work and task records on server storage |
| Scheduler | Submit work at a time, interval or cron schedule |
| Worker loop | Poll pending work every 0.5 seconds and launch executions |
| Local executor | Run the task; send blocking handler work to the thread pool |
| Event hub | Publish progress to subscribers |

The worker and scheduler loops run on the event loop. Each execution gets its
own asynchronous task; only the blocking handler body uses the thread pool.
The lifespan starts and stops the manager. See [background tasks](../guides/tasks.md).

## Server and application responsibilities

| Layer | Owns |
| --- | --- |
| Base server | Event loop, thread pool, mounted applications, lifespan and request registry |
| Composed ASGI server | Configuration plus communication, authentication, sessions, middleware, plugins, storage and tasks |
| Base application | An ASGI callable, its identity, URL mount and attached server reference |
| Routed application | Decorated handlers resolved through its route tree |
| Protocol applications | OpenAPI and MCP views over the same route tree |

Server mixins consume the configuration arguments they understand and forward
the rest. Their ordering matters: tasks depend on storage and must wrap the
base lifespan. A composition that omits a capability does not acquire that
capability's attributes.

An application's server reference is assigned once when it is attached.
Its code identifies it within the server; its mount determines its URL prefix.
The base server itself supplies no identity or session: those come from the
corresponding capabilities.

## The management application

The server application exposes tasks, monitoring, databases, applications and
metrics under `/_server/`, and answers the health probes `/healthz`, `/livez` and
`/readyz` unless an application declares them. Login, users, groups, tags and tokens are under
`/_auth/`, in the authentication application. Its OpenAPI schema lives at
`/_server/_meta/api/schema_json`.

It is always present: the server mounts it with code `_server` when the
configuration names none, and the configuration may only customise it
(a subclass, its well-known documents). The process of an application mounted
with `spawner="subprocess"` has none: its `/_server/` calls go to the server.

## Source map

Use these entry points when you want to follow the implementation. Class names
and file paths are kept here so the explanations above can focus on behaviour.

| Area | Source entry points |
| --- | --- |
| Server and dispatch | [AsgiServer](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/asgi_server.py), [BaseServer](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/server.py), [ApplicationParent](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/application_parent.py), [request registry](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/request_registry.py) |
| HTTP middleware | [Composition](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/middleware/__init__.py), [chain builder](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/middleware/base.py) |
| Requests and responses | [RoutedApplication](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/routed_application.py), [Request](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/request.py), [Response](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/response.py), [streaming](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/streaming.py) |
| Lifecycle | [Lifespan](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/lifespan.py), [thread pool](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/pool.py) |
| Configuration | [Recipe builder](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/config/builder.py), [layering](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/config/default_config.py), [handler](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/config/handler.py), [templates](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/config/templates.py) |
| Sessions and identity | [Session capability](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/session/mixin.py), [session store](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/session/store.py), [authentication](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/auth/mixin.py), [authentication application](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/auth_app/auth_app.py), [authentication store](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/auth_app/auth_store.py) |
| WebSocket | [WSX connection](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/wsx.py), [transport](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/websocket.py), [payload](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/wsx_payload.py) |
| Applications in other processes | [KajennBus](https://github.com/kajenn-org/kajenn-kbus), [KBusMixin](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/kbus_mixin.py), [KBusServiceMixin](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/kbus_service.py), [RemoteParent](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/remote/parent.py), [spawner](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/spawner.py), [HTTP record](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/http_record.py) |
| Tasks | [Capability](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/tasks/mixin.py), [manager and collaborators](https://github.com/kajenn-org/kajenn/tree/main/src/kajenn/tasks) |
| Applications | [Base contract](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/application.py), [protocol views](https://github.com/kajenn-org/kajenn/tree/main/src/kajenn/applications), [management application](https://github.com/kajenn-org/kajenn/blob/main/src/kajenn/server_app/server_app.py) |

## Where to go next

- [Concepts](../concepts.md) — the model with practical examples.
- [How-to guides](../guides/index.md) — configure and use each capability.
- [Specification](https://github.com/kajenn-org/kajenn/blob/main/SPECIFICATION.md)
  — the founding decisions and their rationale.
