# kajenn

[![PyPI](https://img.shields.io/pypi/v/kajenn)](https://pypi.org/project/kajenn/)
[![Tests](https://github.com/kajenn-org/kajenn/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/kajenn-org/kajenn/actions/workflows/tests.yml)
[![Codecov](https://codecov.io/gh/kajenn-org/kajenn/branch/main/graph/badge.svg)](https://app.codecov.io/gh/kajenn-org/kajenn)
[![Documentation](https://readthedocs.org/projects/kajenn/badge/?version=latest)](https://kajenn.readthedocs.io/en/latest/)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://github.com/kajenn-org/kajenn/blob/main/pyproject.toml)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue)](LICENSE)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/branding/kajenn-logo-dark.png">
    <img src="assets/branding/kajenn-logo.png" alt="kajenn" width="200">
  </picture>
</p>

*A spicy ASGI application server.*

**Status**: Beta. This README describes the `main` checkout; the PyPI badge
shows the published package version. For the examples documented here, follow
the [checkout installation instructions](docs/getting-started.md#installation).

kajenn is an ASGI application server with the features FastAPI leaves to the user — sessions, authentication,
websocket channels, tasks, MCP, storage — and a base server application included.

Based on genropy history and genro-modules.

## Why kajenn?

Pronounced “KAY-jen”, kajenn plays on cayenne and Cajun: spicy, with rhythm.

## Packages in this distribution

| Import package | Content |
|---|---|
| `kajenn` | server core and app-side contract |
| `kajenn.server_app` | base server application (a subpackage of the core), mounted on every server under `/_server` |
| `kajenn.auth_app` | authentication application: users, groups, tags, tokens, OIDC; the site declares it with the code `_auth` |
| `kajenn.auth_app.ui` | optional browser pages of `_auth`, with the `auth-ui` extra |

`AsgiServer` imports the server application and mounts it when no declared
application has the code `_server`.

## Project

- Documentation: https://kajenn.org
- Organization: https://github.com/kajenn-org
- Orchestration: [kajenn-orchestra](https://github.com/kajenn-org/kajenn-orchestra)
- Django adapter: [kajenn-django](https://github.com/kajenn-org/kajenn-django)

## License

Apache License 2.0, copyright Softwell S.r.l.

## Offline data jobs

Run trusted deployment code against a configured database with Kajenn stopped.
The database and application configuration must be available.

```sh
kajenn db upgrade ./config.py default
kajenn db batch ./config.py default --job shop.align --run-id release42
```

Both commands build the configuration without serving requests or scheduling tasks.
Only the handler for the selected database opens. No other handler is started,
though a shared handler can own several databases. Choose a handler explicitly
advertising `upgrade` or `batch` in its capabilities, e.g. the companion
`kajenn_db.asqueel.AsqueelJobsHandler`. The two synchronous calls are
`handler.upgrade(name)` and `handler.batch(name, job=code, run_id=identifier)`.
Call them through `server.run_sync` from an async application. No additional HTTP
route is installed. Restrict execution to trusted operators.

Commands print the database name and handler result as JSON. An exception gives
a nonzero exit code. Reuse an ID to resume the same batch, or use a fresh ID for
a new run. These operations are independent of schema plan and apply. Review the
schema separately before running scripts that depend on it.
