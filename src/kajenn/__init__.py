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

"""The public surface of the kajenn server core.

Every name a site composes a server from is here and listed in
``__all__``: the base server and the shipped composition, the app-side
contract and its routed base, the configuration grammar and its handler, the
capability mixins (auth, sessions, middleware, plugins, storage,
communication), the authentication application and its store, the
request/response pair, the HTTP exceptions, the KajennBus
and MCP surfaces, the tasks grammar and the ASGI type aliases.

``__version__`` is read from the installed distribution.

A name loads its module on first use. Thus an interpreter that needs only an
application class does not load the HTTP server, the storage or the login
libraries. The import block below is for the type checkers only; ``_MODULES``
is what runs.
"""

from importlib import import_module as _import_module
from importlib.metadata import version as _distribution_version
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .application import ApplicationGrammar, BaseApplication, broadcast_hook
    from .asgi_server import AsgiServer
    from .auth import AuthMixin
    from .auth_app import AuthApplicationBase, AuthStore, FileAuthStore
    from .kbus_mixin import KBusMixin
    from .config import (
        AsgiConfigBuilder,
        AsgiServerGrammar,
        BaseConfiguration,
        ConfigError,
        ConfigurationHandler,
        DefaultConfig,
    )
    from .db import DbHandlerBase
    from .exceptions import (
        HTTPBadRequest,
        HTTPException,
        HTTPForbidden,
        HTTPNotFound,
        HTTPUnauthorized,
        HTTPUnprocessableContent,
        HTTPUnsupportedMediaType,
        KBusCallError,
        Redirect,
        WebSocketDisconnect,
    )
    from .mcp import McpEngine, McpError
    from .middleware import BaseMiddleware, MiddlewareMixin
    from .plugin_mixin import PluginMixin
    from .plugins import OpenAPIPlugin, OpenAPITranslator, router_openapi
    from .request import Request, UploadedFile
    from .request_registry import RegisteredRequest, RequestRegistry
    from .response import Response
    from .routed_application import RoutedApplication
    from .server import BaseServer
    from .session import (
        Avatar,
        MemorySessionStore,
        Session,
        SessionMixin,
        SessionStore,
    )
    from .spa_application import SpaApplicationBase
    from .spa_page import Page
    from .spa_registry import SpaRegistry
    from .site_home import SiteHome
    from .storage_mixin import StorageMixin
    from .tasks import TaskGrammar
    from .types import ASGIApp, Message, Receive, Scope, Send

__all__ = [
    "ASGIApp",
    "ApplicationGrammar",
    "AsgiConfigBuilder",
    "AsgiServer",
    "AsgiServerGrammar",
    "AuthApplicationBase",
    "AuthMixin",
    "AuthStore",
    "Avatar",
    "BaseApplication",
    "BaseConfiguration",
    "BaseMiddleware",
    "BaseServer",
    "KBusCallError",
    "KBusMixin",
    "ConfigError",
    "ConfigurationHandler",
    "DbHandlerBase",
    "DefaultConfig",
    "FileAuthStore",
    "HTTPBadRequest",
    "HTTPException",
    "HTTPForbidden",
    "HTTPNotFound",
    "HTTPUnauthorized",
    "HTTPUnprocessableContent",
    "HTTPUnsupportedMediaType",
    "McpEngine",
    "McpError",
    "Message",
    "MemorySessionStore",
    "MiddlewareMixin",
    "OpenAPIPlugin",
    "OpenAPITranslator",
    "Page",
    "PluginMixin",
    "Receive",
    "Redirect",
    "RegisteredRequest",
    "Request",
    "RequestRegistry",
    "Response",
    "RoutedApplication",
    "Scope",
    "Send",
    "Session",
    "SessionMixin",
    "SessionStore",
    "SiteHome",
    "SpaApplicationBase",
    "SpaRegistry",
    "StorageMixin",
    "TaskGrammar",
    "UploadedFile",
    "WebSocketDisconnect",
    "__version__",
    "broadcast_hook",
    "router_openapi",
]

# Derived from the installed distribution: pyproject.toml is the single place a
# release bump touches, so the two cannot drift apart.
__version__ = _distribution_version("kajenn")

#: The module of each public name, loaded on first use.
_MODULES = {
    "ApplicationGrammar": ".application",
    "BaseApplication": ".application",
    "broadcast_hook": ".application",
    "AsgiServer": ".asgi_server",
    "AuthMixin": ".auth",
    "AuthApplicationBase": ".auth_app",
    "AuthStore": ".auth_app",
    "FileAuthStore": ".auth_app",
    "KBusMixin": ".kbus_mixin",
    "AsgiConfigBuilder": ".config",
    "AsgiServerGrammar": ".config",
    "BaseConfiguration": ".config",
    "ConfigError": ".config",
    "ConfigurationHandler": ".config",
    "DefaultConfig": ".config",
    "DbHandlerBase": ".db",
    "HTTPBadRequest": ".exceptions",
    "HTTPException": ".exceptions",
    "HTTPForbidden": ".exceptions",
    "HTTPNotFound": ".exceptions",
    "HTTPUnauthorized": ".exceptions",
    "HTTPUnprocessableContent": ".exceptions",
    "HTTPUnsupportedMediaType": ".exceptions",
    "KBusCallError": ".exceptions",
    "Redirect": ".exceptions",
    "WebSocketDisconnect": ".exceptions",
    "McpEngine": ".mcp",
    "McpError": ".mcp",
    "BaseMiddleware": ".middleware",
    "MiddlewareMixin": ".middleware",
    "PluginMixin": ".plugin_mixin",
    "OpenAPIPlugin": ".plugins",
    "OpenAPITranslator": ".plugins",
    "router_openapi": ".plugins",
    "Request": ".request",
    "UploadedFile": ".request",
    "RegisteredRequest": ".request_registry",
    "RequestRegistry": ".request_registry",
    "Response": ".response",
    "RoutedApplication": ".routed_application",
    "BaseServer": ".server",
    "Avatar": ".session",
    "MemorySessionStore": ".session",
    "Session": ".session",
    "SessionMixin": ".session",
    "SessionStore": ".session",
    "SpaApplicationBase": ".spa_application",
    "Page": ".spa_page",
    "SpaRegistry": ".spa_registry",
    "SiteHome": ".site_home",
    "StorageMixin": ".storage_mixin",
    "TaskGrammar": ".tasks",
    "ASGIApp": ".types",
    "Message": ".types",
    "Receive": ".types",
    "Scope": ".types",
    "Send": ".types",
}


def __getattr__(name: str) -> Any:
    """Load the public ``name`` from its module and keep it on the package."""
    module = _MODULES.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = globals()[name] = getattr(_import_module(module, __name__), name)
    return value


def __dir__() -> list[str]:
    """The public names, loaded or not, with what the package already holds."""
    return sorted({*globals(), *__all__})
