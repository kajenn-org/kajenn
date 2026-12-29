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

"""The configuration of one application, sent to its own process.

``dump_configuration`` runs in the server. It writes the part of the live
configuration that one application may read, as bytes. ``load_configuration``
runs in the process of the application. It writes the same elements again, with
the same grammar, and gives a handler that answers the same reads. The process
does not execute ``config.py`` and does not import the other applications.

The payload holds:

- the sections ``site``, ``databases``, ``plugins``, ``openapi`` and ``storage``.
  On a host using the Asqueel auth store, only an explicitly selected,
  separate server database and the application's own bindings travel;
- the attributes of ``server``, without ``host`` and ``port``, and its
  ``tasks``. The other children (``session``, ``websocket``, ``kbus``) stay in
  the server;
- ``applications.<code>`` alone, without ``applications.default``;
- the ``cache_ttl`` of ``_auth`` and optional public login URLs, apart from the tree.

The ``worker_credential`` of the application stays in the server, also when it is
a resolver: no path and no name of a variable leaves.

A resolver travels as a resolver: it reads the environment of the process that
receives it, and the payload does not hold its value. ``variable_names`` gives
the variables that these resolvers read. A class or a function
travels as ``module:name``, thus the other process must be able to import it. A
class written in ``config.py`` is a ``ConfigError`` that names it, and so is a
value of a type that the payload cannot hold. A class that the recipe wrote as
text is sent as a class: only the process of the application imports it.

The payload is JSON, and each value that JSON cannot hold carries the name of
its type. TYTX json is not used here: it gives back a tuple as a list, and the
text ``"5::L"`` as a number.
"""

from __future__ import annotations

import datetime
import decimal
import importlib
import json
import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any

from genro_bag import BagResolver
from genro_bag.resolvers import EnvResolver

from .builder import AsgiConfigBuilder
from .elements import ClassName
from .handler import ConfigError, ConfigurationHandler

__all__ = ["ReceivedConfiguration", "dump_configuration", "load_configuration", "variable_names"]

#: Sections considered for transport. Database bindings are filtered before encoding.
SECTIONS = ("site", "storage", "databases", "plugins", "openapi")

#: The attributes of ``server`` that only the server uses.
SERVER_ONLY = ("host", "port")

#: The attributes of an application that only the server uses.
APPLICATION_SERVER_ONLY = ("worker_credential",)

#: The types JSON holds as they are.
PLAIN = (type(None), bool, int, float, str)

#: Per type that travels as text: how it is written, and how it is read back.
AS_TEXT: dict[type, tuple[Callable[[Any], str], Callable[[str], Any]]] = {
    bytes: (bytes.hex, bytes.fromhex),
    decimal.Decimal: (str, decimal.Decimal),
    datetime.datetime: (datetime.datetime.isoformat, datetime.datetime.fromisoformat),
    datetime.date: (datetime.date.isoformat, datetime.date.fromisoformat),
    datetime.time: (datetime.time.isoformat, datetime.time.fromisoformat),
    datetime.timedelta: (
        lambda value: f"{value.days} {value.seconds} {value.microseconds}",
        lambda text: datetime.timedelta(*map(int, text.split())),
    ),
    type(Path()): (str, Path),
}

READERS = {kind.__name__: read for kind, (_, read) in AS_TEXT.items()}


def dump_configuration(config: ConfigurationHandler, code: str, *,
                       login_settings: dict[str, str] | None = None) -> bytes:
    """The part of ``config`` that the application ``code`` may read, as bytes.

    Reads the live tree: an application added to a running server is there, a
    recipe on the disk is not read again. An unknown ``code``, and a value that
    cannot travel, are a ``ConfigError``.
    """
    payload = _Encoder().configuration(config, code)
    if login_settings is not None:
        payload["login_settings"] = _login_urls(login_settings)
    return json.dumps(payload).encode()


def _login_urls(settings: dict[str, str]) -> dict[str, str]:
    """Only public links may cross the process boundary."""
    urls = {}
    for key in ("dialogUrl", "logoutUrl"):
        value = settings.get(key)
        if not isinstance(value, str):
            raise ConfigError(f"login_settings.{key} must be a string")
        urls[key] = value
    return urls


def variable_names(config: ConfigurationHandler, code: str) -> set[str]:
    """The environment variables that the application ``code`` reads in its configuration.

    They are those of each ``EnvResolver`` that ``dump_configuration`` sends. No
    resolver is called. The errors are those of ``dump_configuration``.
    """
    encoder = _Encoder()
    encoder.configuration(config, code)
    return encoder.variables


def load_configuration(payload: bytes) -> ReceivedConfiguration:
    """The handler over the configuration that ``dump_configuration`` wrote."""
    received = json.loads(payload)
    return ReceivedConfiguration(
        received["sections"], _decode(received["credential_cache_ttl"]),
        received.get("login_settings"))


class ReceivedConfiguration(ConfigurationHandler):
    """The configuration of one application, in the process of that application.

    ``credential_cache_ttl`` is the ``cache_ttl`` that the server declares for
    ``_auth``, ``None`` when it declares none.

    The ``storage`` section is written at its first read: its grammar comes from
    the storage library, and an application that uses no storage does not load it.
    """

    def __init__(self, sections: list[dict[str, Any]], credential_cache_ttl: Any,
                 login_settings: dict[str, str] | None = None) -> None:
        self._login_settings = None if login_settings is None else _login_urls(login_settings)
        self.credential_cache_ttl = credential_cache_ttl
        self._storage = next((item for item in sections if item["tag"] == "storage"), None)
        recipe = ReceivedRecipe([item for item in sections if item is not self._storage])
        super().__init__(recipe)

    @property
    def login_settings(self) -> dict[str, str] | None:
        """A fresh copy of the public URLs supplied at bootstrap, if any."""
        return None if self._login_settings is None else self._login_settings.copy()

    def __call__(self, path: str, *args: Any, **kwargs: Any) -> Any:
        self._write_storage_for(path)
        return super().__call__(path, *args, **kwargs)

    def node(self, path: str) -> Any:
        self._write_storage_for(path)
        return super().node(path)

    def _write_storage_for(self, path: str) -> None:
        """Write the ``storage`` section when ``path`` is the first to read it."""
        if self._storage is None or path.partition(".")[0] != "storage":
            return
        storage, self._storage = self._storage, None
        _write(self.builder.source[self.root_label], storage)


class ReceivedRecipe(AsgiConfigBuilder):
    """The recipe whose elements are the ones received."""

    default_config = False

    def __init__(self, sections: list[dict[str, Any]]) -> None:
        super().__init__()
        self.sections = sections

    def main(self, root: Any) -> None:
        configuration = root.configuration()
        for section in self.sections:
            _write(configuration, section)


def _write(parent: Any, element: dict[str, Any]) -> None:
    """Write one received element, and its children, under ``parent``."""
    attributes = {name: _decode(value) for name, value in element["attributes"].items()}
    made = getattr(parent, element["tag"])(**attributes)
    for child in element["children"]:
        _write(made, child)


class _Encoder:
    """Writes the configuration of one application for JSON.

    ``variables`` collects the variable of each ``EnvResolver`` where the value
    is still an object: in the JSON a text of the recipe can look like a resolver.
    """

    def __init__(self) -> None:
        self.variables: set[str] = set()

    def configuration(self, config: ConfigurationHandler, code: str) -> dict[str, Any]:
        """The payload of the application ``code``, ready for JSON."""
        application = config.node(f"applications.{code}")
        if application is None:
            raise ConfigError(f"application {code!r} is not in the configuration")
        if config.auth_database_name is None:
            # Even a direct export before server construction must fail closed.
            store = config.node("applications._auth.store")
            auth = config.node("applications._auth")
            options = auth.attr.get("store") if auth is not None else None
            if store is not None:
                options = store.attr
            if options and getattr(options.get("store_class"), "requires_host_database", False):
                raise ConfigError("bind the _auth database before exporting worker configuration")
        sections = []
        for name in SECTIONS:
            node = config.node(name)
            if node is None:
                continue
            if name == "databases" and config.auth_database_name is not None:
                # The shared auth model may contain credentials, resolvers or a
                # non-serializable instance. Filter before describe/encode.
                selected = application.attr.get("db_name")
                if selected == config.auth_database_name:
                    raise ConfigError(f"application {code!r} must use a separate database binding")
                children = [self.describe(child, f"databases.{child.label}")
                            for child in node.value or () if child.label == selected]
                if children or config.node(f"applications.{code}.databases") is not None:
                    sections.append(self.element("databases", name, node.attr, children))
                continue
            sections.append(self.describe(node, name))
        server = config.node("server")
        if server is not None:
            attributes = {
                name: value for name, value in server.attr.items() if name not in SERVER_ONLY}
            tasks = config.node("server.tasks")
            sections.append(self.element("server", "server", attributes, [
                self.describe(node, "server.tasks") for node in (tasks,) if node is not None]))
        sections.append(self.element("applications", "applications", {}, [
            self.describe(application, f"applications.{code}", APPLICATION_SERVER_ONLY)]))
        auth = config.node("applications._auth")
        ttl = None if auth is None else auth.attr.get("cache_ttl")
        return {
            "sections": sections,
            "credential_cache_ttl": self.encode(ttl, "applications._auth.cache_ttl"),
        }

    def describe(self, node: Any, path: str, without: tuple[str, ...] = ()) -> dict[str, Any]:
        """One element with its children, ready for JSON; ``without`` names attributes left out."""
        children = [self.describe(child, f"{path}.{child.label}") for child in node.value or ()]
        attributes = {name: value for name, value in node.attr.items() if name not in without}
        return self.element(node.node_tag, path, attributes, children)

    def element(self, tag: str, path: str, attributes: dict[str, Any],
                children: list[dict[str, Any]]) -> dict[str, Any]:
        """The JSON form of an element. ``_meta`` belongs to the grammar, which writes it again."""
        encoded = {}
        for name, value in attributes.items():
            if name == "_meta":
                continue
            if name == "handler_class" and isinstance(value, str):
                value = ClassName(value)
            encoded[name] = self.encode(value, f"{path}.{name}")
        return {"tag": tag, "attributes": encoded, "children": children}

    def encode(self, value: Any, path: str) -> Any:
        """``value`` for JSON: plain values as they are, the others as ``[type, content]``."""
        kind = type(value)
        if kind in PLAIN:
            return value
        if kind is ClassName:
            return ["reference", str(value)]
        if kind in AS_TEXT:
            return [kind.__name__, AS_TEXT[kind][0](value)]
        if kind in (list, tuple):
            return [kind.__name__, [self.encode(item, path) for item in value]]
        if kind is dict:
            return ["dict", [[self.encode(name, path), self.encode(item, path)]
                             for name, item in value.items()]]
        if isinstance(value, BagResolver):
            if isinstance(value, EnvResolver):
                self.variables.add(value.var_name)
            described = value.serialize()
            return ["resolver", [_reference(kind, path), self.encode(described["args"], path),
                                 self.encode(described["kwargs"], path)]]
        if isinstance(value, (type, types.FunctionType, types.BuiltinFunctionType)):
            return ["reference", _reference(value, path)]
        raise ConfigError(
            f"{path}: a {kind.__name__} cannot be sent to the process of the application")


def _decode(value: Any) -> Any:
    """The value that ``_Encoder.encode`` wrote."""
    if not isinstance(value, list):
        return value
    kind, content = value
    if kind in READERS:
        return READERS[kind](content)
    if kind == "list":
        return [_decode(item) for item in content]
    if kind == "tuple":
        return tuple(_decode(item) for item in content)
    if kind == "dict":
        return {_decode(name): _decode(item) for name, item in content}
    if kind == "resolver":
        reference, args, kwargs = content
        return _referenced(reference)(*_decode(args), **_decode(kwargs))
    return _referenced(content)


def _reference(value: Any, path: str) -> str:
    """``module:name`` of a class or a function that another process can import.

    The name must lead to the same object in the module already loaded. The
    module of ``config.py`` is not among the loaded ones, and the main script of
    the other process is another file.
    """
    module, name = value.__module__, value.__qualname__
    found: Any = None if module == "__main__" else sys.modules.get(module)
    for part in name.split("."):
        found = getattr(found, part, None)
    if found is not value:
        raise ConfigError(
            f"{path}: {name!r} (module {module!r}) cannot be imported by the process of the "
            "application: write it in a module that Python can import, not in config.py")
    return f"{module}:{name}"


def _referenced(reference: str) -> Any:
    """The class or the function that ``_reference`` named."""
    module, _, name = reference.partition(":")
    found: Any = importlib.import_module(module)
    for part in name.split("."):
        found = getattr(found, part)
    return found
