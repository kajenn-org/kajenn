# Mounting applications

A `BaseApplication` has a `code` (its registry name) and `mount` (its first URL
segment). Both may be class attributes or constructor kwargs. By default the
code is the lowercase class name and the mount is the code. `mount=""` is the
root application; `mount=None` requests the default mount.

```python
from kajenn import AsgiServer, RoutedApplication
from genro_routes import route


class Greeting(RoutedApplication):
    @route()
    def index(self):
        return {"application": self.code}


server = AsgiServer(applications=[
    (Greeting, {"code": "home", "mount": ""}),
    (Greeting, {"code": "catalog", "mount": "shop"}),
])
```

`/index` reaches `home`; `/shop/index` reaches `catalog` with `path="/index"`.
A named mount wins over the root application. Without a root application,
`default="catalog"` makes `/` redirect to `/shop/` with status 307 and preserves
the query string. Other unmatched paths remain 404. A mount is one segment;
put deeper routing inside the application.

## Hosting another ASGI application directly

Wrap an existing ASGI callable in `BaseApplication`. This small adapter delegates
HTTP and explicitly delegates WebSocket scopes to the hosted application:

```python
from kajenn import BaseApplication


class HostedApplication(BaseApplication):
    def __init__(self, asgi_app, **kwargs):
        self.asgi_app = asgi_app
        super().__init__(**kwargs)

    async def __call__(self, scope, receive, send):
        await self.asgi_app(scope, receive, send)

    async def serve_websocket(self, scope, receive, send):
        await self.asgi_app(scope, receive, send)
```

Pass the class and its constructor parameters to the server (the hosted callable
itself remains an instance):

```python
server = AsgiServer(applications=[
    (HostedApplication, {"asgi_app": existing_asgi_app, "code": "external"}),
])
```

This is a composition fragment: supply your existing ASGI callable first. The
server strips the mount from `path`; it does **not** add it to `root_path`.
If a hosted framework needs a public URL prefix for generated links, configure
or adapt that framework's scope handling explicitly. This adapter does not
forward ASGI lifespan events: initialize and close the hosted framework through
the adapter's `on_startup` and `on_shutdown` hooks as required by that framework.

The raw WebSocket seam owns its handshake and Origin/auth checks. Read
[WebSockets](websockets.md) before exposing it.

To host an application in **another process**, declare it with `spawner=` on
its own `application` element (`spawner="subprocess"`): the server starts a
process that serves only that application, and its
routes stay reachable through `server.kbus_call(path, data)`. The process
does not execute `config.py`: it receives from the server the configuration of
its own application. Write the application class in a module that Python can
import, for example beside `config.py`, not inside it.

The process does not inherit the environment of the server. A value written
with an `EnvResolver` reaches it without a declaration. Name the other
variables, for example those a library reads, with `environment_names`:

```python
apps.application(code="shop", app_class=Shop, spawner="subprocess",
                 environment_names=["LD_LIBRARY_PATH", "OPENAI_API_KEY"])
```

When the package of the application is not installed with the server, write the
class as text. The server does not import it:

```python
apps.application(code="shop", mount="shop", app_class="shop_package:Shop",
                 spawner="subprocess")
```

`code` and `mount` are then required. Below that element write only
`parameters`, `request`, `databases` and `plugin_configuration`.

When a platform starts the process, for example in a container, declare
`spawner="prepared"`. See [applications in containers](containers.md).

The other applications are not in the process: `self.server.applications`
raises an error there. Send them a command with `self.server.kbus_call`.

The process
connects back to the server over the kbus library; `server.kbus(address=...)`
chooses where the server listens — `unix://<path>` or
`wss://<host>:<port>/<path>` with `certfile`, `keyfile` and optionally
`cafile`, a private unix socket when omitted; plain `ws://` is refused.
`external_address` is the address that the processes call, when it differs from
`address`. The
limits `max_frame`, `max_meta`, `max_route`, `max_pending`, `stream_window` and
`write_buffer` bound what travels. See [the KajennBus protocol](../design/kbus-protocol.md).

The mount in the server is a transparent wire: the application receives a
request exactly as it would in the server's process — method, path, query
string, headers, channel, identity, the `kajenn.kbus` flag of a bus call, the
`genro.page_id` and `genro.reply_path` of a WSX message — and the caller gets
the same status, headers and body. An exception the application raises before
answering is raised again in the server, whose middleware answers it. The mount
forwards every request header, the `Authorization` header included, except the
session cookie of the server. It drops a `Set-Cookie` with the name of that
cookie from the answer. It never verifies a credential; the channel the request carries travels with it. The
process verifies the credential through `/_auth/authenticate` in the server's
process, reached over the bus. A session lives in the server: the proxy
forwards its identity, and only when the request carries no `Authorization`
header. In the process `scope["session"]` is `None`: a handler reads the
identity, not the session object.

### Pages that retain server-side state

Use `SpaApplicationBase` when a browser opens several pages that share a
login and each page needs its own server-side data. A page can call its
owning application's methods through `self.application`.

```python
from genro_routes import route
from kajenn import Page, SpaApplicationBase


class Editor(Page):
    def title(self):
        return self.store["title"]


class Notebook(SpaApplicationBase):
    page_class = Editor

    @route()
    def tab(self, _request=None):
        page = self.open_page(_request)
        page.store["title"] = "Untitled"
        return {"page_id": page.page_id}

    @route()
    def title(self, page_id, _request=None):
        page = self.get_page(_request, page_id)
        return {"title": page.title()}
```

Mount `Notebook` like any routed application. Kajenn creates one registry in
the process serving that mount. With `persistent=True` (the default), a page
ID reuses one instance. Set `persistent=False` on the application declaration
to construct one instance per request, or set `persistent` on a page class
to override the application setting. In both modes the page store survives
instance recreation. `registry.release_page_instance(page_id, connection_id=cid)`
evicts only the cached instance.

The browser uses the Kajenn session cookie. Its session data holds a separate
connection ID for each SPA. After a password or OIDC login through `_auth`,
the next page operation adopts the verified session identity. The first login
can carry a guest's user store forward. A second browser joining an existing
user sees that user's store. Each browser keeps its connection and page stores.
A credential presented for a single request cannot claim a visit.

A client opens its page channel with a WSX envelope addressed to
`/<mount>/_wsx/openchannel`, carrying the page ID in the envelope. The
application checks the page against the session before Kajenn binds the
socket. A coroutine can then call `await page.send_message(path, data)`.
The result reports whether the message was written to the socket. With
`spawner="subprocess"`, the SPA keeps the stores and the front delivers
messages to the browser.

Use `close_page(request, page_id)` when a tab closes, or `close_connection(request)`
to release the whole visit. An inactive visit expires after the session TTL.
Page operations collect expired visits opportunistically. The built-in stores
live in memory for the lifetime of their registration. To bind application
data, set `registry_class` to a `SpaRegistry` subclass and override
`new_store`, `page_attached`, `page_user_changed` or `page_detached`.
Those hooks run while the registry lock is held. Keep them short and
synchronize application updates that span multiple store reads or writes.
