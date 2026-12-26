# The KajennBus protocol

The KajennBus is the internal communication of one kajenn instance. An
application declared with `spawner=` runs in a process of its own, and the
server reaches it over the kbus library (`kajenn-kbus` on PyPI, import `kbus`):
one `kbus.Dispatcher` in the server, one member per process, one kbus stream
per forwarded HTTP request and one `kbus.Message` per bus call. An application in the server's own process travels on nothing:
`kbus_call` hands its message straight to `serve_kbus_message`.
Communication between instances is klink, not this bus. This page is the
contract of the carriage — what is on it, what bounds it, and what a peer may
assume. It is design material, not a how-to; the wire format of a kbus frame
belongs to the kbus library.

## The dispatcher and the `server` member

In the lifespan of a server that declares an external application, before any
application hook runs, `KBusMixin`:

- builds one `kbus.Dispatcher` with the limits of `server.kbus` and listens on
  its address: `unix://<path>` or `wss://<host>:<port>/<path>`, or, when none is
  configured, a unix socket in a fresh private directory (mode 0700). A
  `wss://` dispatcher presents `certfile`/`keyfile`; plain `ws://` is refused,
  so a token never crosses a network in clear;
- connects one in-process member named `server`, admitted with a random secret.
  Every forwarded request (`member.open("<code>", message)`) and every call
  towards an external application goes out through it, and its handler serves
  the calls the processes make.

At shutdown the processes are stopped first, then the dispatcher is closed,
before `lifespan.shutdown.complete` reaches the server.

## The URL and the token

For every spawn the server mints a fresh token (`secrets.token_hex(32)`) and
writes it as the secret of the application's code on the dispatcher. A relaunch
overwrites it, so the token of the previous process stops admitting. The
spawner receives ONE URL and puts it in the environment variable
`KAJENN_KBUS_PARENT`:

- `unix://<code>:<token>@<socket path>`
- `wss://<code>:<token>@<host>:<port>/<path>` — the process verifies the
  dispatcher's certificate with `server.kbus(cafile=...)` when given, with the
  system's authorities otherwise

The location is the one of `server.kbus(external_address=...)` when given: a
process in another container calls the server by name, not at the address the
dispatcher listens on. Without it, the location is the listening address.

What the process needs before it connects travels in a second variable,
`KAJENN_KBUS_OPTIONS`: the limits of `server.kbus` and the path of `cafile`, as
JSON. It carries nothing else.

The command line is `<python> -P -m kajenn.remote --path <folder>...` and
nothing more: the token never appears among the arguments. The folders are
those of `config.py` and the working directory, each only when the server
imports from it. The process removes both variables from its environment,
splits the name and the token from the address and connects a
`kbus.Member(<code>, secret=<token>)`. A member with an unknown name or a
wrong secret is refused by the dispatcher (`kbus.Rejected`).

## A process that a platform starts

With `spawner="prepared"` the server mints no token and gives no environment.
The secret of the application's code on the dispatcher is its
`worker_credential`, which the server reads again every 10 seconds:

- a new value replaces the secret, and the server drops the connection of the
  member that entered with the old one;
- without a usable value for 60 seconds, the server deletes the secret and drops
  the connection.

The platform runs `python -P -m kajenn.remote --wait`. The URL is
`wss://<code>@<host>:<port>/<path>`, and the secret comes from the file that
`KAJENN_WORKER_CREDENTIAL_FILE` names. `KAJENN_KBUS_OPTIONS` is optional.

The process repeats the connection and `server.configuration` until it has the
configuration. One attempt lasts 10 seconds at most. The pause between two
attempts grows from 1 to 30 seconds. After that:

- when `on_startup` raises, the process calls `server.joined` with
  `started = false` and ends with code 1;
- when the connection is lost before `server.joined`, the process enters again
  for 30 seconds at most, and compares the new configuration with the first one.
  It ends when they differ. It does not build the application again;
- when the connection is lost after `server.joined`, the process ends.

The dispatcher gives each connection an identifier. `server.joined`,
`server.application_failed` and the loss of a connection carry it. A message of
an old connection does not touch the process that took its place.

See [applications in containers](../guides/containers.md) for the platform side.

## The environment of the process

The process does not inherit the environment of the server. The server gives:

- the variables of kajenn: `KAJENN_FRAME_MAX_BYTES` and
  `KAJENN_HTTP_MAX_BODY_BYTES`;
- each variable that an `EnvResolver` reads, in the part of the configuration
  the process receives;
- each variable that the recipe names in
  `application(environment_names=[...])`.

`PYTHONPATH` is not in the list: a recipe that needs it names it.

The spawner adds the variables that describe the machine of the process.
`SubprocessSpawner` starts the process on the machine of the server, and copies
`PATH`, `HOME`, `TMPDIR`, `TZ`, `LANG`, `LC_ALL` and `LC_CTYPE`. In a container
they come from its image.

## The configuration

The process does not read `config.py`. After it connects it calls
`server.configuration` with `meta = {"protocol": <int>, "version": <str>}`. The
reply carries the live configuration of that moment, reduced to what the
application can read: the site, a part of the server section, `storage`,
`databases`, `plugins`, `openapi` and the branch of the application itself. A
value written with an `EnvResolver` travels as the name of the variable.

Applications read `server.login_settings` synchronously. Each read returns
a fresh dictionary with `dialogUrl` and `logoutUrl`, or `None` if there is
no login dialog. The primary reads the current authentication application.
Workers receive only these public links at bootstrap. Restart workers after
changing the links. A primary that omits the optional field gives workers
`None`. No application registry, credentials or authorization decision
travels in this field.

`protocol` is a number that changes only when the dialogue between the server
and the process changes. A different number is refused with `kbus.Refused`
before the configuration travels. The server writes both versions in its log.
The process accepts the configuration only as the reply to its own call.

The classes of the configuration travel as import paths. A class written
inside `config.py` has no such path: the server writes an error that names it,
and the application stays disabled. Write the application in a module that
Python can import, for example beside `config.py`.

The recipe can write the class as text, `app_class="module:Class"`. The server
then never imports it, and its package is not necessary in the server. `code`,
`mount` and `spawner` are required. Below that element the server accepts only
the elements of `ApplicationGrammar`: it does not know the words of a grammar
that the class declares. A database handler of the application can also be text.

## Joined

The process builds only its own application over the configuration it
received. It runs that application's `on_startup`, then calls `server.joined`
with
`meta = {"well_known": {...}, "default_well_known": {...}, "declared_tags": [...],
"system_users": [...], "broadcast_hooks": [...], "serves_websocket": <bool>,
"uses_session_websocket": <bool>, "uses_spa_visits": <bool>, "pid": <pid>,
"started": <bool>}`:
the first two dicts are the application's `active_well_known()` and
`active_default_well_known()`, public path → route; the two lists of dicts are
its `declared_tags` and `system_users`. The server indexes those paths for that
application, replacing those of a previous process, tells the spawner the role
joined, records the pid and keeps the two lists on the mount. When the
authentication application is mounted, it creates the missing records they
declare. A dict that is not made of non-empty strings, a list that is not made
of dicts, a declared path another application declares, or a default
another application gives, is refused with `kbus.Refused`: the process ends
and is relaunched. A declared path never conflicts with another application's
default: the declared one answers. See [well-known URLs](../guides/hidden-paths.md).

`broadcast_hooks` and the three booleans after it tell the mount what the class
offers. The server never reads it from the class, which it may not have.

`started` is false when `on_startup` raised. The application then stays
disabled and answers 503, as an application of the server's own process does.

Until it has joined, the process serves only `remove`. A mount answers 503 and `kbus_call` towards it
raises `KBusCallError` with status 503; its well-known paths answer 404
"unimplemented well-known URL".

## What a process may send

The process of an application talks only to the server. A hook of the
dispatcher reads the name of the sender, which the dispatcher writes, and
refuses with `kbus.Refused`:

- a message to another process: call its route with `kbus_call`, which goes
  through the server;
- a stream to the server;
- a route of the `server` member other than a mounted route, `configuration`,
  `joined`, `send_message`, `applications_broadcast`, `spa_push` and
  `application_failed`.

A mounted route receives the identity that the process declares, without the
tags `SERVER_ADMIN` and `AUTH_ADMIN`. Thus no process can use a management
route.

A `kbus_call` to a path under the mount of the application itself does not
leave the process. For any other path the server decides who answers. When it
is the application that asks, for example an application on the site root, the
server answers `meta = {"own_path": <path>}` and serves nothing. The process
then serves the call itself at that path. Thus an own call never waits for one
of the `max_calls` slots that the requests in progress hold. A `kbus_post` has
no answer: the server forwards it as a request.

A chain through another application does use a second slot: when each request of
`alfa` calls `beta`, and `beta` calls `alfa`, all the slots of `alfa` can be in
use. The calls then answer 503 after `request_timeout`.

## Removal

`/_server/applications/remove` and `server.application_failed(app)` remove an
application. In the process, `application_failed` calls
`server.application_failed`. The server takes the code from the name of the
sender and answers when the removal started. The removal continues when that
answer is lost, and the process is not started again.

1. The mount answers 503.
2. The server calls `<code>.remove`. The process runs `on_remove` on the real
   application and answers. The server waits for `shutdown_timeout_seconds`
   at most; past it the log says that `on_remove` did not complete.
3. The server interrupts the streams of that process, open or not yet
   accepted. It deletes the token and refuses each message that still arrives.
4. The server stops the process. The process does not run `on_shutdown`.
5. The mount answers 404. When the application failed and is `mandatory`, the
   server closes its public part.

A second request for the same application waits for the same removal. The
removal lasts until the server starts again and reads the configuration, or
until `/_server/applications/add` adds the application.

## Forget credentials

`/_auth/tokens/revoke`, `/_auth/tokens/delete`,
`/_auth/forget_credential` and the removal of the temporary administrator
empty the server's credential cache, then
call `<code>.forget_credentials` on every joined process, all at once, before
they answer: `meta = {"credential": <credential>}` drops that credential, an
empty `meta` drops every cached credential. The process evicts its own cache
and replies with an empty message. A process the bus cannot reach, or that
does not reply within 5 seconds, is relaunched, or disconnected when a platform
starts it: the new process starts with
an empty cache, and the mount answers 503 until it joins. Once the route has
answered, no new request, served by the server or by an external application,
accepts the credential; a request already past authentication is not
interrupted. A process that joins later starts with an empty cache.

## Running a method in the process

`RemoteApplication.remote_call(name, *args, **kwargs)` calls
`<code>.remote_call` with `meta = {"method": <name>}` and the arguments as TYTX
json (`{"args", "kwargs"}`). The process runs that method, sync or async, on its
application and replies with the result as TYTX json. This is how a broadcast
hook reaches an application in its own process. Only the dedicated process
serves the call, and only for the `server` member: any other is refused with
`kbus.Refused`. No answer within `request_timeout` raises `TimeoutError`; an
exception of the method arrives as `kbus.RemoteError`.

## Messages to a SPA page

The page channel of a SPA application lives in the server. A process that sends
a message to a page calls `server.spa_push` with
`meta = {"cid", "user", "page_id", "path"}` and the serialized message as
payload. The server delivers it on the page's socket and replies
`meta = {"delivered": true | false}`. The call is accepted only from the
process of an external application.

## The envelope

A message carries the request in `meta` and the body in the payload:

| `meta` key | Meaning |
| --- | --- |
| `format` | `"http"` (the payload is an `HttpRecord` request) or `"json"` (the payload is the request data as TYTX json, so `Decimal`, `date` and the other typed values keep their type) |
| `path` | the route's path |
| `auth` | `{"identity", "group", "tags"}` of the caller's avatar, with optional `"data"` as the TYTX json string of its data Bag when the Bag is nonempty |
| `channel` | becomes `scope["kajenn.channel"]` |
| `kbus` | `true` on a forwarded request that reached the server as a bus call; becomes `scope["kajenn.kbus"]` |
| `spa_visit` | the visit of a SPA application (`uses_spa_visits`), prepared by the server; becomes `scope["kajenn.spa_visit"]`, only on a message from the `server` member |
| `genro` | `{"page_id", "reply_path"}`, the keys present on the forwarded scope; each becomes `scope["genro.<key>"]` |

`auth` is read by the execution point (`RoutedApplication.execute`) as the
caller's avatar, restoring `data` into its Bag; absent `data` leaves an empty Bag.
The key `credential` is reserved and still unread. Other keys
travel untouched; the keys kbus reserves for itself (`id`, `kind`, `route`,
`from`, `via`) cannot be set.

An `http` message opens a stream (below); the reply of a `json` call carries
`status`, `format: "json"` and the response body as TYTX json: the bus scope
has the `x-tytx-transport: json` header, so the route answers in TYTX json,
a single typed value included.

## The answer stream

A forwarded HTTP request opens one stream, the request record as the opening
message. The process answers on it:

- one message `meta = {"status", "headers", "route_name"}`, empty payload, at
  `http.response.start` — headers as `[name, value]` latin-1 text pairs;
  `route_name` is the name of the route that answered, `""` when there is none.
  The mount writes it in its own scope, for the HTTP metrics of the server;
- one message `meta = {"more_body"}` per `http.response.body`, the chunk as
  payload;
- the close of its direction after the body whose `more_body` is false.

The mount writes `http.response.start` on the first message and one
`http.response.body` per following message with the `more_body` it carries, so
a buffered answer stays one closing body and a chunked one (an SSE stream is
one) reaches the client chunk by chunk. `max_frame` binds one chunk, not the
answer. The mount's own direction carries no data and closes once the answer
is written.

- A client that sends `http.disconnect` while the answer runs aborts the
  stream: in the process the application's `receive` returns
  `http.disconnect` and its task is cancelled. A `WSK` request is not watched:
  its answer is buffered and adapted in the process, as one closing body.
- `request_timeout` bounds the wait for a `max_calls` slot and for the first
  message, together; never the length of the stream.
- A process that dies before the first message answers as in the table below;
  after it, the answer ends without its terminal body.
- An application that fails after its start, or returns without finishing its
  body, aborts the stream: the answer ends without its terminal body.

## The websocket stream

When the application class defines `serve_websocket`, a websocket on its mount
opens one stream with `meta = {"format": "websocket", "path"}` and a websocket
scope record as payload (`HttpRecord.encode_websocket`). For a SPA application
that owns a session socket, `meta` also carries `spa_visit` and `auth`. Without it, the socket
goes through WSX as for any application.

For raw sockets the application owns registration. It can call
`server.websockets.register(socket)` and unregister in a `finally` block.
This registry is local to the worker. The primary keeps its own WSX registry.
The primary checks the mount before forwarding. In a worker,
`server.refusal(app)` checks only local readiness, startup failure, removal
and shutdown for the hosted instance. It cannot grant access, check credentials
or report a subsequent administrative change in the primary.

For a classic raw socket the primary keeps the handshake and sends an opaque
`socket_ref` in the opening metadata. The application calls
`await self.server.socket_identity(self, scope)` at handshake and before each
RPC. In the worker this calls `server.socket_identity` with that reference.
The primary checks the dispatcher-assigned sender and connection, the mounted
application and the live stream, then resolves the original Authorization
header or the current session. It checks the binding again after the await.
It returns an avatar or `None` for anonymous callers. A rejected credential or
an inactive stream raises HTTPUnauthorized. Require an authenticated avatar
on protected operations. Never reuse an earlier avatar after a failed lookup.

Closing either side invalidates the reference. The worker receives neither
the session cookie nor Authorization. SPA visits keep their existing checks.
Kajenn remote protocol 2 requires updating both ends together. This does
not change the KBus wire protocol.

Every ASGI websocket event crosses the stream as one message, in both
directions, starting with the client's `websocket.connect`:

- `meta` carries every key of the event but `text` and `bytes` — `type`, and
  `code`/`reason` for a close or a disconnect; headers as `[name, value]`
  latin-1 text pairs;
- a `text` event has the UTF-8 text as payload and `meta["text"] = True`; a
  `bytes` event has the bytes as payload and `meta["bytes"] = True`.

In the process the application's `serve_websocket` runs with `receive`/`send`
bound to the stream. The client's `websocket.disconnect` crosses, then the
mount closes its direction; the application returning closes the process's
direction. A stream that ends or fails makes the application's `receive`
return `websocket.disconnect` with code 1006. A process that has not joined,
dies or aborts the stream closes the client's socket with code 1011. A client
event over `max_frame` makes the mount end the stream: the client's socket
closes with code 1009.

## Serving a message: `serve_kbus_message`

`KBusMixin` adds `kbus_call(path, data)`, `kbus_post(path, data)` and
`serve_kbus_message` to the server. `serve_kbus_message` is the one place a
message becomes an ASGI scope, served through the demux, with the avatar
rebuilt from `auth`, no session and `"kajenn.kbus": True`.

A route answers `kbus_call` the same way whether its application runs in the
server's process or in a spawned one. A failing handler answers 500 with
`"<Type>: <message>"` as TYTX json; `kbus_call` raises `KBusCallError`
for a status of 400 or more. On an answer stream, an exception raised before
the answer started travels back as one message `{"failure"}` and is raised
again in the server (see the HTTP record); an exception other than an
`HTTPException` arrives there as an `ExternalFailure` carrying the original
`"<Type>: <message>"`, so a `kbus_call` or a WSX message answers the same text
as in the server's process, and only the spawned process logs its traceback.

In an application's dedicated process, a `kbus_call` to a path outside its own
application goes to
the `server` member, which serves it through the demux exactly like an
in-process call; a transport failure raises `KBusCallError` with status 503.
An application on the site root sends each of its paths to the server, which
knows the other mounts.

## What the application finds in `self.server`

`self.server` in the process is a `RemoteParent`, not a server. It answers by
itself for `config`, `storage`, the databases, `run_sync`, `run_on_loop`,
`requests`, `state`, `external_url` and `debug`. It asks the server for
`authenticate`, `kbus_call`, `kbus_post`, `send_message` and
`applications_broadcast`, with the same arguments and answers.

- `applications` raises a `RuntimeError`: the other applications are not in the
  process. Send a command to a route of the other application with `kbus_call`.
- The server refuses an `applications_broadcast` of a method that
  `BaseApplication` declares, for example `on_shutdown`.
- A broadcast skips an application that has not joined yet. Thus a broadcast
  from `on_startup` does not reach the application that asks. While a new
  process replaces a lost one, the broadcast fails for that application.

## Statuses at the mount

`RemoteApplication` maps the outcome of a forwarded request:

| Outcome | Status |
| --- | --- |
| a body over `KAJENN_HTTP_MAX_BODY_BYTES`, or a message over the dispatcher's `max_frame` (`kbus.FrameTooLarge`) | 413 |
| the process has not joined, `kbus.NoSuchMember`, `kbus.LinkLost`, a stream aborted before its first message, or no `max_calls` slot and first message within `request_timeout` | 503 |
| an error reply | 502 |

At most `max_calls` requests per mount wait for their first message at once; the slot is released at the first message, so a long answer holds no slot.

## Relaunch

A joined member that disconnects while the server runs is handed back to its
spawner; a process that exits without being stopped
(before or after it joined) is handed back too, one relaunch for the two
signals of one process. A process that a platform starts is not relaunched: the
server counts the loss and waits for the next one. In the process, the closed connection to the server
ends the process. The relaunches of an application are spaced by a backoff measured from
the previous start: 1 s, doubling up to 30 s, back to 1 s once the process
stayed joined 60 s; attempts are not limited, one relaunch is pending per role
at most, and `stop` cancels it and ends the process at shutdown (killed past
`shutdown_timeout_seconds`). The token identifies a start: a
pid does not, because each container has its own. `Spawner` is the interface
other backends implement; `SubprocessSpawner` is the `"subprocess"` one, and
`PreparedSpawner` the `"prepared"` one, which starts nothing.

## Limits

`server.kbus(address, external_address, certfile, keyfile, cafile, max_frame, max_meta,
max_route, max_pending, stream_window, write_buffer)`: the six limits build the
dispatcher's `kbus.Limits`, and an application's dedicated process uses the
same ones. An omitted
limit keeps the kbus default. An `address` or an `external_address` in any other form than `unix://` or
`wss://`, `ws://` included, is a boot error, and so is a `wss://` address
without `certfile` and `keyfile`.

## The HTTP record

A forwarded HTTP call travels as an `HttpRecord`: the magic `b"HTTP"`, a
version byte, the metadata length and the metadata as ASCII JSON, then the body
bytes. The body is never interpreted. `encode_request`/`decode_request` carry an
ASGI http scope reduced to its transportable fields — `method`, `path`,
`raw_path`, `root_path`, `query_string`, `headers`, `scheme`, `server`,
`client`, `http_version` — with ordered header pairs, so duplicates survive.
`encode_response`/`decode_response` carry a status, text headers and a body;
the answer stream does not use them.

`BufferedAsgiEndpoint` calls the application at the far end of a `WSK` request:
it presents one complete request message and buffers the whole response,
bounded on both sides by `max_body_size`, and by default refuses a chunked or
event-stream answer instead of buffering it. It holds no state of its own, so routing and
whatever persists across calls stay outside the application call.

`RemoteApplication`, the server's mount of an external application, is a
transparent wire: the application receives a request exactly as it would in
the server's process — method, path, query string, headers, channel, avatar,
`kajenn.kbus`, `genro.page_id` and `genro.reply_path` — and the caller gets the
same status, headers and body, a streamed answer chunk by chunk. The mount
forwards every header of the request, the `Authorization` header included, and
never verifies a credential. The channel the request already carries travels as
`meta.channel`; the proxy sets no default. The process verifies the forwarded
`Authorization` header through `authenticate_credential`, which reaches
`/_auth/authenticate` in the server's process over the bus, with the channel. `meta.auth` on a
proxied request is the server's session identity (or an avatar a middleware put
on the server's scope); a header never becomes `meta.auth`. `meta.kbus` is set
only when the server's scope carries `kajenn.kbus`, and `meta.genro` only when
it carries `genro.page_id` or `genro.reply_path`.

An exception the application raises before its answer starts does not become a
response in the process: the first message of the answer is
`{"failure": {"status", "detail", "headers"}}` for an `HTTPException` (plus
`location` for a `Redirect`), `{"failure": {"detail"}}` for any other
exception, each with its `route_name`, and the mount raises it again, so the server's middleware answers it
as it answers an application of its own. `scope["session"]` stays `None` in the
process: the session store lives in the server.

## The body ceiling

`KAJENN_HTTP_MAX_BODY_BYTES` bounds the body a mount reads before forwarding
it; a body over it answers 413. Values must be integers.

## Not part of this contract

The KajennBus carries the identity as a string, the group as a string or null, the string tags and optional plain
data of an authenticated `Avatar`, and nothing else of the session: no `Avatar`
or `Bag` objects, no pickle. The far endpoint rebuilds an `Avatar` and its data
Bag from those fields. Bag node attributes are not part of the plain data.

`BufferedAsgiEndpoint` refuses a streaming answer: the answer stream and the
websocket stream above carry streaming answers and raw sockets without it.
