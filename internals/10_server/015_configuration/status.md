# Configuration — current state

**Version**: 0.5 · **Last Updated**: 2026-12-25 · **Status**: 🔴 evidence refreshed; design ratification unchanged

Verified against source revision `63fb326` (develop baseline). Test references
below identify the executable contracts; they are not a new coverage percentage.
Authentication passages updated against `dfc3941`, the runtime tree against
`c22729c`.

## Recipe, grammar and precedence

`AsgiConfigBuilder` combines the contrib configuration builder with
`AsgiServerGrammar`. A recipe overrides `main(self, root)`.
`AsgiConfigBuilder` carries the `site_section` and `storage_mounts` hooks.
`site_section` writes the `site` section only when the recipe sets `site_name`
or `site_home`. `storage_mounts` writes the default layout: `site:` anchored to
the working directory when the recipe runs, and `home:` on `site_home`, or on
the folder of `site:` when no home is set. `BaseConfiguration` supplies the
package defaults: its `main` writes the site, server and storage sections,
`server_section` writes a bare `server`, and `storage_key` is the key material
hook of the storage section.

`DefaultConfig.parents_for` layers package defaults, optional machine defaults,
then the site recipe. `default_config=False` opts out of machine defaults; an
explicit missing path raises `ConfigError`. The machine home resolves from the
explicit argument, `KAJENN_HOME`, then `~/.kajenn`.

`ConfigurationHandler` is a read interface. Its inherited precedence is written
value, grammar signature default, call-site default, then `KeyError`. Closed
signatures are read attribute by attribute; open kwargs use resolved runtime
values. `BaseApplication.config` reads relative to `applications.<code>`.
`AsgiServer` consumes the resulting kwargs and builds applications itself.

`AsgiServer` without a configuration source writes its constructor kwargs into
a `ShortcutConfiguration` layered over the `default` template
(`DefaultConfiguration`). `server.config` is a `ConfigurationHandler` on both
roads.

Claim anchors: [`AsgiConfigBuilder`](../../../src/kajenn/config/builder.py#AsgiConfigBuilder), [`AsgiServerGrammar`](../../../src/kajenn/config/elements.py#AsgiServerGrammar), [`AsgiServer`](../../../src/kajenn/asgi_server.py#AsgiServer), [`site_section`](../../../src/kajenn/config/builder.py#AsgiConfigBuilder.site_section), [`storage_mounts`](../../../src/kajenn/config/builder.py#AsgiConfigBuilder.storage_mounts), [`BaseConfiguration`](../../../src/kajenn/config/builder.py#BaseConfiguration), [`storage_key`](../../../src/kajenn/config/builder.py#BaseConfiguration.storage_key), [`server_section`](../../../src/kajenn/config/builder.py#BaseConfiguration.server_section), [`DefaultConfig`](../../../src/kajenn/config/default_config.py#DefaultConfig), [`parents_for`](../../../src/kajenn/config/default_config.py#DefaultConfig.parents_for), [`ConfigError`](../../../src/kajenn/config/handler.py#ConfigError), [`ConfigurationHandler`](../../../src/kajenn/config/handler.py#ConfigurationHandler), [`ShortcutConfiguration`](../../../src/kajenn/config/templates.py#ShortcutConfiguration), [`_build_config`](../../../src/kajenn/asgi_server.py#AsgiServer._build_config).

Behavior evidence: `tests/core/test_site_home.py::test_a_homeless_server_has_no_site_section_at_all`, `test_the_home_anchors_the_home_volume_and_site_stays_where_it_was`, `tests/core/test_config.py::test_a_server_composed_in_code_has_one_too`.

## Server and application vocabulary

The grammar declares eight sections: `site`, `server`, `middleware`,
`storage`, `applications`, `databases`, `plugins` and `openapi`. The OpenAPI
root section has no current core consumer; open issue kajenn-org/kajenn#6 "Wire or drop the openapi
configuration section" covers it. `server` includes `shutdown_timeout_seconds`
and `debug`; its children are `session`, `tasks`, `websocket` and `kbus`.
`websocket.origins` is a comma-separated recipe value converted to a list;
`max_concurrent` defaults to 16. `debug` reaches the server as `server.debug`.

- **`site`** carries `name` and `home`. `site_kwargs` turns them into the
  `site_name` and `site_home` kwargs; `AsgiServer` wraps `site_home` in a
  `SiteHome`.
- **`server.kbus`** carries `address`, `external_address`, `certfile`, `keyfile`, `cafile` and six
  limits: `max_frame`, `max_meta`, `max_route`, `max_pending`, `stream_window`
  and `write_buffer`. The limits build a `kbus.Limits`. An address that is not
  `unix://` or `wss://`, and a `wss://` address without `certfile` and
  `keyfile`, raise `ValueError`.
- **`applications`.** An application entry declared with `spawner` becomes a
  `RemoteApplication`. Its `app_class` can be text, `"module:Class"`: the entry
  becomes a `ClassName`, with the grammar `UnimportedGrammar`, and the server
  never imports the class. `code` and `mount` are then required. An application's dedicated process receives the site, a
  part of the server section, the shared sections and its own branch; it builds
  that application without the `PROXY_OPTIONS`.
- **`_server` entry.** `application(code="_server")` without `app_class` gets
  `ServerApplication`. An `app_class` that is not a `ServerApplication`
  subclass raises `ValueError`.
- **`databases`.** `databases()` returns one descriptor per database:
  `name`, `owner`, `handler_class` and `params`. The server's databases have
  owner `None`; an application's databases are named `<owner>:<code>`.
- **Orchestration helpers.** `orchestration_kwargs`, `commander_kwargs` and
  `group_kwargs` read `applications.<code>.orchestration`. No caller exists in
  `src/` or `tests/`. Open issue kajenn-org/kajenn#5 "Decide whether the
  orchestration, commander and group kwargs seam stays in kajenn" covers them.

Storage mounts use the storage application's foreign grammar. Each application
mounts its own `app_class.grammar` under `applications.<code>`, so whatever an
application adds to the vocabulary is read from its own subtree and never from
a server-level section. That is what lets an application arrive with words the
core has never heard of.
Authentication is configured on `application(code="_auth",
app_class=AuthApplicationBase, cache_ttl=...)`. Its grammar declares `store`,
`login`, `oidc`/`provider` and `self_registration`. The application builds its
store on first use and manages its temporary administrator at startup.

Claim anchors: [`configuration`](../../../src/kajenn/config/elements.py#AsgiServerGrammar.configuration), [`site`](../../../src/kajenn/config/elements.py#AsgiServerGrammar.site), [`server`](../../../src/kajenn/config/elements.py#AsgiServerGrammar.server), [`websocket`](../../../src/kajenn/config/elements.py#AsgiServerGrammar.websocket), [`kbus`](../../../src/kajenn/config/elements.py#AsgiServerGrammar.kbus), [`site_kwargs`](../../../src/kajenn/config/handler.py#ConfigurationHandler.site_kwargs), [`server_kwargs`](../../../src/kajenn/config/handler.py#ConfigurationHandler.server_kwargs), [`applications()`](../../../src/kajenn/config/handler.py#ConfigurationHandler.applications), [`databases()`](../../../src/kajenn/config/handler.py#ConfigurationHandler.databases), [`orchestration_kwargs`](../../../src/kajenn/config/handler.py#ConfigurationHandler.orchestration_kwargs), [`_server` default class](../../../src/kajenn/config/builder.py#AsgiConfigBuilder.__getattr__), [`RemoteApplication` built](../../../src/kajenn/asgi_server.py#AsgiServer._configured_kwargs).

Behavior evidence: `tests/core/test_server_app_always_present.py::test_the_recipe_customises_without_app_class`, `test_a_class_that_is_not_a_server_application_is_refused`, `tests/core/test_external_application_streaming.py::test_an_answer_larger_than_one_frame_streams_through`.

## What changes at runtime: the `applications` branch

The general writable configuration tree remains unimplemented: there is no
`apply_configuration` or handler mutator, and `ConfigurationHandler` exposes
reading only.

One branch is live. `AsgiServer.watch_applications` subscribes to
`applications`, reached as `server.application_nodes`: a node written there
installs an application, a node taken away removes it, and a
`plugin_configuration` block written or changed under an application runs that
application's hook again. The change stays in the memory of the process. Nothing
subscribes to the other sections.

An application that applies settings of its own while running does so over its
own subtree, with its own validation and its own lock. Nothing in the core
commits such a change, and a bounded operation of that kind is not evidence
that the general live-tree design has landed.

Claim anchors: [`ConfigurationHandler`](../../../src/kajenn/config/handler.py#ConfigurationHandler), [`watch_applications`](../../../src/kajenn/asgi_server.py#AsgiServer.watch_applications), [`application_nodes`](../../../src/kajenn/asgi_server.py#AsgiServer.application_nodes).

Behavior evidence: `tests/core/test_live_applications.py::TestLiveApplications`, `tests/core/test_plugin_configuration.py::test_a_line_changed_on_a_running_server_is_applied`.

## Remaining design distance

- **Survivable application failure.** design.md §5 describes an application
  that declares a failure of its own survivable, so that the server starts
  without it. The code has the opposite declaration, `mandatory`: when an
  application gives up, a `mandatory` one closes the public part of the server
  and any other is only removed
  ([application.py](../../../src/kajenn/application.py#BaseApplication)). It does
  not cover the construction:
  `AsgiServer` instantiates every configured application in `__init__`, and an
  exception there stops the construction
  ([asgi_server.py](../../../src/kajenn/asgi_server.py#AsgiServer._configured_kwargs)).

## Source and test evidence

- [src/kajenn/config/builder.py](../../../src/kajenn/config/builder.py)
- [src/kajenn/config/default_config.py](../../../src/kajenn/config/default_config.py)
- [src/kajenn/config/elements.py](../../../src/kajenn/config/elements.py)
- [src/kajenn/config/handler.py](../../../src/kajenn/config/handler.py)
- [src/kajenn/config/templates.py](../../../src/kajenn/config/templates.py)
- [src/kajenn/asgi_server.py](../../../src/kajenn/asgi_server.py)
- [tests/core/test_config.py](../../../tests/core/test_config.py)
- [tests/core/test_config_env.py](../../../tests/core/test_config_env.py)
- [tests/core/test_site_home.py](../../../tests/core/test_site_home.py)
- [tests/core/test_server_app_always_present.py](../../../tests/core/test_server_app_always_present.py)
