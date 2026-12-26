# Copyright 2025 Softwell S.r.l.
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

"""AsgiServerGrammar — the configuration grammar of ``AsgiServer``.

The grammar the server class exposes as ``AsgiServer.grammar``: one
``configuration`` root (the contrib ``ConfigBuilder`` element, OVERRIDDEN here
with the full closed section list) whose sections describe the whole site.
Every section is a singleton (``[0:1]``), so labels are clean and every path is
stable and hand-writable: ``configuration.server``,
``configuration.storage``, ``configuration.applications.<code>``.

Authoring conventions inherited from contrib/config:

- attributes are ANNOTATED, so their signature defaults reach the read stack of
  ``ConfigurationHandler`` (an unannotated parameter never enters
  ``call_args_validations``);
- an attribute whose value may come from outside (env, file, url) is annotated
  ``<type> | BagResolver`` and receives the resolver IN PLACE — there are no
  ``^pointer`` strings in this dialect;
- the recipe orchestrates in ``main`` and delegates each section to a method
  taking the PARENT node.

Sections:

- ``server`` — the runtime options (``host``, ``port``, ``external_url``,
  ``max_threads``, ``shutdown_timeout_seconds``) plus the server-domain children ``session``
  (the session TTL) and ``tasks`` (declared by ``TaskGrammar``, the class that
  peels ``tasks=``).
- ``middleware`` — one ``{name: bool | dict}`` switch per middleware.
- ``storage`` — the mount point of genro-storage's own grammar: the mounts of
  the server's ``StorageManager``, plus the section's ``storage_key``.
- ``applications`` — the app collection keyed by ``code``; each entry MOUNTS
  the grammar its ``app_class`` carries.
- ``databases`` — the server's databases and their default ``handler_class``.
- ``plugins`` — the router plugins armed on every routed app.
- ``openapi`` — the OpenAPI metadata, declared by the grammar and read by no
  core consumer.

Authentication is NOT a section of this dialect: it is configured under the
element of the application mounted with code ``_auth``, in the words its
grammar declares.

An application's own vocabulary is NOT a section of this dialect: it belongs to
the application that owns it, so its words live in the grammar that application
carries and its recipe is written under ``applications.<code>``.

A recipe subclasses ``AsgiConfigBuilder`` and overrides ``main(self, root)``;
application classes are imported and passed as objects::

    from myshop.app import Application as Shop

    class ServerConfiguration(AsgiConfigBuilder):
        def main(self, root):
            cfg = root.configuration()
            cfg.server(host="127.0.0.1", port=8000)
            cfg.middleware(cors=True)
            cfg.applications(default="shop").application(code="shop", app_class=Shop)
"""

from __future__ import annotations

from typing import Annotated, Any

from genro_bag import BagResolver
from genro_builders.builder import Regex, element

from ..application import CODE_PATTERN, ApplicationGrammar, DatabaseGrammar
from ..tasks.mixin import TaskGrammar


class UnimportedGrammar(ApplicationGrammar):
    """The words under an application whose class is written as text.

    The server does not import that class, thus it does not know the words of
    its own grammar: only those of every application are accepted. A database
    handler is a class of the application too, and can be text.
    """

    @element(node_label="databases", sub_tags="database", collection_key="code")
    def databases(self, handler_class: type | str = None) -> None:
        """``DatabaseGrammar.databases``, with ``handler_class`` also as text."""

    @element(parent_tags="databases", sub_tags="")
    def database(
        self,
        code: Annotated[str, Regex(CODE_PATTERN)] = None,
        handler_class: type | str = None,
        **params: Any,
    ) -> None:
        """``DatabaseGrammar.database``, with ``handler_class`` also as text."""


class ClassName(str):
    """The class of an application as text, ``"module:Class"``: the server never imports it.

    ``application(app_class="module:Class")`` stores the text as this type.
    """

    grammar = UnimportedGrammar


class AsgiServerGrammar(TaskGrammar, DatabaseGrammar):
    """Configuration grammar of ``AsgiServer``: the site layout, reading elsewhere.

    Grammar only — the runtime reads the built tree through
    ``ConfigurationHandler``, never through this class. Capability-owned
    companions are composed explicitly (``TaskGrammar`` — the ``tasks`` child of
    ``server``, owned by ``TaskMixin``; ``DatabaseGrammar`` — the ``databases``
    section, shared with every application's grammar).
    """

    @element(
        sub_tags=(
            "site[0:1],server[0:1],middleware[0:1],"
            "storage[0:1],applications[0:1],databases[0:1],plugins[0:1],openapi[0:1]"
        ),
        node_label="configuration",
    )
    def configuration(self) -> None:
        """Root element of the configuration document (one per recipe).

        Overrides the contrib root with the full section list of this dialect.
        Each section is a singleton, so its label IS its tag and every path
        below it is stable.
        """

    @element(parent_tags="configuration", sub_tags="")
    def site(
        self,
        name: str | BagResolver = None,
        home: str | BagResolver = None,
    ) -> None:
        """The site's identity: the name it is filed under and the folder it owns.

        ``name`` is the name of its card, ``<KAJENN_HOME>/sites/<name>.json``.

        ``home`` is the site's own folder. Inside it every site-owned path is
        relative and named — the recipe, ``static/``, ``data/frozen_users``,
        ``data/sessions``, ``sockets/``, ``logs/``, ``run/`` — and the server
        hands the folder out as ``server.site_home`` (``SiteHome``). It anchors
        the default ``home:`` storage volume — beside ``site:``, the site's
        folder as the configuration declares it — and with no home declared the
        two coincide.

        A site declares both in its recipe (the ``site_name`` / ``site_home``
        attributes of ``AsgiConfigBuilder`` write this element); the CLI writes
        them from the card. A configuration carrying a ``name`` is a site the
        CLI recognises: ``kajenn serve <path>`` files its card, so the next
        boot is ``kajenn serve <name>``.
        """

    @element(parent_tags="configuration", sub_tags="session[0:1],tasks[0:1],websocket[0:1],kbus[0:1]")
    def server(
        self,
        host: str | BagResolver = None,
        port: int | BagResolver = None,
        external_url: str | BagResolver = None,
        max_threads: int | BagResolver = None,
        shutdown_timeout_seconds: float | BagResolver = None,
        debug: bool | str | BagResolver = None,
        abort_on_fatal_boot_error: bool | BagResolver = None,
    ) -> None:
        """Server runtime options.

        ``host``/``port`` become the defaults of ``AsgiServer.serve``.

        ``external_url`` is the server's PUBLIC base address — what the server
        calls itself when it hands its own URL to a third party
        (``https://shop.example.com``; a trailing slash is stripped). It is not
        the listener: behind a proxy the bind address and the public address
        differ, and only the latter is meaningful to an outside caller.
        Optional: without it (or with a resolver that yields nothing) the
        server's ``external_url`` is ``None`` and the ``external_links``
        capability is off, so a route declaring
        ``env_requires="external_links"`` — the OIDC routes of ``_auth``, whose
        ``redirect_uri`` is absolute — is not available. The ``default``
        template writes ``EnvResolver("KAJENN_EXTERNAL_URL", default="")``.

        ``max_threads`` sizes the server's thread pool: ``BaseServer`` peels it
        and hands it to ``WorkPool`` (omitted, the stdlib default
        ``min(32, cpu + 4)`` applies).

        ``debug`` is the DECLARED usage mode the core never branches on (the CLI
        spells it ``--debug``): ``True``, or a comma-separated string of
        parameters an application reads for itself.

        ``abort_on_fatal_boot_error`` (``True``) chooses what a ``FatalBootError``
        of the startup does — a step of the server itself, such as a database
        of the server that does not open: ``True`` ends the process; ``False``
        keeps it up for ``_server`` only, every other application answering 503
        and ``/readyz`` not ready.

        ``shutdown_timeout_seconds`` (5.0) bounds how long uvicorn waits for open
        connections at shutdown before cancelling them: one endless response —
        an SSE stream a client never closes — would otherwise hold the process
        for ever, and the lifespan shutdown that stops the applications would
        never run.

        Children are server-domain: ``session`` (the session TTL), ``tasks``
        (the task backbone, declared by ``TaskGrammar``), ``websocket`` and
        ``kbus``.
        """

    @element(parent_tags="server", sub_tags="")
    def websocket(
        self,
        origins: str | BagResolver = None,
        max_concurrent: int | BagResolver = None,
    ) -> None:
        """Websocket options, server-domain like the session and the tasks.

        ``origins`` is the comma-separated list of Origins a handshake may come
        from — ``*`` admits every one, and the default, an empty list, admits
        only the host the handshake came to. A handshake with no ``Origin`` at
        all passes either way: the gate exists against a page on another site,
        not against a client of its own.

        ``max_concurrent`` is how many messages of ONE connection may be served
        at once (default 16). The control ping is answered outside it, so a
        connection whose slots are all busy still answers "are you there".
        """

    @element(parent_tags="server", sub_tags="")
    def kbus(
        self,
        address: str | BagResolver = None,
        certfile: str | BagResolver = None,
        keyfile: str | BagResolver = None,
        cafile: str | BagResolver = None,
        external_address: str | BagResolver = None,
        max_frame: int | BagResolver = None,
        max_meta: int | BagResolver = None,
        max_route: int | BagResolver = None,
        max_pending: int | BagResolver = None,
        stream_window: int | BagResolver = None,
        write_buffer: int | BagResolver = None,
    ) -> None:
        """The kbus dispatcher the server starts for its external applications.

        ``address`` is ``unix://<path>`` or ``wss://<host>:<port>/<path>``;
        without it the dispatcher listens on a unix socket in a private
        directory. Any other form, ``ws://`` included, is a boot error: a token
        never crosses a network in clear. Every spawned process is admitted
        with its own name and a token minted for that spawn.

        ``wss://`` needs ``certfile`` and ``keyfile``, the certificate the
        dispatcher presents; the spawned process verifies it with ``cafile``
        when given, with the system's certificate authorities otherwise.

        ``external_address`` is the address that the processes call, in the
        same form, when it is not the one the dispatcher listens on: a process
        in another container calls the server by name
        (``wss://server:9443/kbus``) while ``address`` is ``wss://0.0.0.0:9443/kbus``.

        The six limits build the dispatcher's ``kbus.Limits``; an omitted one
        keeps the kbus default: ``max_frame`` (bytes of one payload),
        ``max_meta`` (bytes of one metadata object), ``max_route`` (bytes of a
        route), ``max_pending`` (calls in flight on one connection),
        ``stream_window`` (messages a stream may send ahead of its reader) and
        ``write_buffer`` (bytes buffered before a writer waits). A request
        whose body does not fit ``max_frame`` answers 413.
        """

    @element(parent_tags="server", sub_tags="")
    def session(
        self,
        ttl: int = None,
        store_class: type = None,
        save_path: str = None,
        **params: Any,
    ) -> None:
        """Session options: the lifetime, the store that keeps them, the snapshot.

        ``ttl`` (seconds) becomes the server's ``session_ttl``.
        ``store_class`` names the backend CLASS — the server instantiates it with
        the remaining attributes (``store_class(**params)``), so a deployment
        that keeps sessions elsewhere declares the class here instead of handing
        the server a built object. ``ttl`` reaches the class as its
        ``default_ttl`` parameter, so a class that does not take it fails at
        boot when ``ttl`` is declared; ``ttl`` and ``default_ttl`` together are
        refused. Omitted, the composition's own ``MemorySessionStore`` applies.

        ``save_path`` is the pickle file the sessions are written to at shutdown
        and read back from at startup — the development survival line. Unset,
        the snapshot is disarmed. ``kajenn serve --name <n>`` writes
        ``<home>/data/sessions/<n>.pickle`` here, or
        ``<KAJENN_HOME>/sessions/<n>.pickle`` when the site has no home.

        Server-domain, so it lives under ``server``, not under an application."""

    @element(parent_tags="configuration", sub_tags="")
    def middleware(
        self,
        security_headers: bool | dict = None,
        errors: bool | dict = None,
        logging: bool | dict = None,
        cors: bool | dict = None,
        session: bool | dict = None,
        **extra: bool | dict,
    ) -> None:
        """Global middleware switches: one ``{name: bool | dict}`` kwarg per
        middleware. A dict value enables the middleware and becomes its
        constructor options. The five declared names are the core's own registry
        (``middleware.default_registry()``); a middleware registered from
        outside (``middleware_registry=``) is written by its own name and rides
        through ``**extra`` — the signature is OPEN so that the switches have
        ONE place, the configuration, whatever registry the class came from."""

    @element(parent_tags="configuration", _meta={"subbuilder": "app:grammar"})
    def storage(self, app: type, storage_key: str | BagResolver = None) -> None:
        """The server's storage, and the MOUNT POINT of genro-storage's grammar.

        This dialect declares NO storage vocabulary of its own: ``app``
        (``StorageManager``, REQUIRED — the subbuilder reference reads the call
        site, so it cannot be defaulted in the signature) carries the grammar
        governing this node's children, and the mounts are written in
        genro-storage's own words — one element per protocol, the tag IS the
        protocol. The elements hang DIRECTLY under this node: the envelope is
        transparent to containment, so the foreign ``mounts`` collection is not
        part of the recipe.

        ``storage_key`` is the at-rest key material of the whole section
        (comma-separated Fernet keys — the first encrypts, all decrypt, for
        rotation), and belongs here rather than on ``server`` because it is
        meaningless without the mounts it unlocks. Give it a resolver so the
        secret stays out of the recipe — a resolver, never a lambda, since a
        callback does not serialize::

            from genro_bag.resolvers import EnvResolver
            from genro_storage import StorageManager

            def storage_section(self, cfg):
                s = cfg.storage(app=StorageManager,
                                storage_key=EnvResolver("GENRO_STORAGE_KEY"))
                s.local(name="site", base_path=".")
                s.s3(name="uploads", bucket="shop-media",
                     default_encrypted="shopspa")

        Omitted entirely, the server builds its default manager: the ``site:``
        and ``home:`` mounts, both on the deployment directory.
        """

    @element(parent_tags="configuration", sub_tags="application", collection_key="code")
    def applications(self, default: str = None) -> None:
        """Collection of applications, each labelled by its ``code``. The
        optional ``default`` names the application ``/`` **redirects to** (307)
        when no application answers the site root; it elects nothing."""

    @element(parent_tags="applications", _meta={"subbuilder": "app_class:grammar"})
    def application(
        self,
        app_class: type | str,
        code: Annotated[str, Regex(CODE_PATTERN)] = None,
        mount: str = None,
        **app_kwargs: Any,
    ) -> None:
        """One application, and the MOUNT POINT of its own grammar.

        ``app_class`` (the imported class, REQUIRED) carries the grammar
        governing this node's children (``app_class.grammar``, subbuilder by
        reference): the site dialect never validates an app's internal
        vocabulary, the app itself declares it. ``code`` is the collection key —
        an identifier (``CODE_PATTERN``), refused by the grammar otherwise —
        ``mount`` the URL prefix (defaulting to ``code``; ``mount=""`` is the
        site root — the one application answering ``/`` and every unclaimed
        path). Remaining kwargs are the app's own constructor kwargs and stay
        open — the envelope's attributes belong to THIS grammar, only its
        children live in the mounted one.

        ``app_class`` can be text, ``"module:Class"``, for an application with
        ``spawner`` whose package is not installed with the server. The server
        does not import it: ``code`` and ``mount`` are then required, and only
        the elements of ``ApplicationGrammar`` can be written below.

        ``spawner="prepared"`` says that a platform starts the process of the
        application, for example in a container. ``worker_credential`` is then
        required: the secret that admits that process, a text or better a
        resolver such as ``FileResolver``. Only the server reads it.
        """

    @element(parent_tags="configuration", sub_tags="plugin", collection_key="code")
    def plugins(self, **extra: bool | dict) -> None:
        """Collection of router plugins, each labelled by its ``code``.
        Materialized as the server's plugin switches (``PluginMixin``): the
        server arms every enabled plugin onto each routed app it hosts.

        A plugin is normally one ``plugin`` child. The signature is OPEN as
        well, so a switch may also be written as an attribute of the collection
        — the short form the shortcut uses, and the one a plugin registered
        from outside (``plugin_registry=``) needs."""

    @element(parent_tags="plugins", sub_tags="")
    def plugin(self, code: str = None, enabled: bool = True, **options: Any) -> None:
        """One router plugin: ``code`` (the collection key), optional
        ``enabled`` (set False to leave it unarmed) and arbitrary options handed
        to ``router.plug(code, **options)``."""

    @element(parent_tags="configuration", sub_tags="")
    def openapi(
        self,
        title: str = None,
        version: str = None,
        description: str = None,
    ) -> None:
        """OpenAPI metadata: ``title``, ``version``, ``description``.

        Grammar only: no core consumer reads this section.
        A routed application takes its document metadata from its own
        ``openapi_info`` attribute, not from here."""
