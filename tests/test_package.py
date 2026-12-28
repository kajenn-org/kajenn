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

"""Contract: the version is the installed one and the public api is the declared one.

The names of the package load on first use: an interpreter pays only for what it names.
"""

import importlib
import subprocess
import sys
from importlib.metadata import version

import pytest

import kajenn
import kajenn.server


def test_version():
    # __version__ IS the installed distribution's version — never a literal
    # that a release bump can leave behind.
    assert kajenn.__version__ == version("kajenn")


def test_root_exports_public_api():
    expected = [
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
    assert kajenn.__all__ == expected
    for name in expected:
        assert hasattr(kajenn, name)


def test_server_exports_its_constants():
    # The three tunables of the server module are public: each is the default
    # of a constructor kwarg or a published limit.
    for name in ("REFUSED_RETRY_AFTER_SECONDS", "SHUTDOWN_TIMEOUT_SECONDS", "WEBSOCKET_MAX_CONCURRENT"):
        assert name in kajenn.server.__all__
        assert hasattr(kajenn.server, name)


def loaded_after(statement: str) -> set[str]:
    """The modules a new interpreter holds after ``statement``."""
    code = f"import sys\n{statement}\nprint('\\n'.join(sys.modules))"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    return set(done.stdout.split())


def test_the_package_alone_loads_none_of_its_parts():
    loaded = loaded_after("import kajenn")
    assert not loaded & {"jwt", "httpx", "uvicorn", "genro_storage"}
    assert not {name for name in loaded if name.startswith("kajenn.")}


def test_the_configuration_reader_loads_neither_the_storage_nor_the_server_application():
    loaded = loaded_after("import kajenn.config.handler, kajenn.config.builder")
    assert not loaded & {"genro_storage", "kajenn.server_app", "kajenn.config.templates"}


def test_an_application_class_loads_neither_the_http_server_nor_the_login_libraries():
    loaded = loaded_after("from kajenn import RoutedApplication, SpaApplicationBase")
    assert not loaded & {"jwt", "httpx", "uvicorn", "genro_storage"}


def test_the_parent_of_an_application_loads_no_http_server():
    loaded = loaded_after("import kajenn.application_parent, kajenn.kbus_service")
    assert not loaded & {"uvicorn", "genro_storage", "kajenn.server", "kajenn.asgi_server"}


@pytest.mark.parametrize("package", ["kajenn", "kajenn.config"])
def test_every_public_name_loads_in_a_new_interpreter(package):
    # One interpreter per name: a name must not work only because another
    # name loaded what it needs.
    names = [name for name in importlib.import_module(package).__all__ if name != "__version__"]
    running = [
        subprocess.Popen([sys.executable, "-c", f"from {package} import {name}"],
                         stderr=subprocess.PIPE, text=True)
        for name in names
    ]
    failed = {name: process.communicate()[1] for name, process in zip(names, running)
              if process.wait() != 0}
    assert failed == {}


def test_a_name_the_package_does_not_have():
    with pytest.raises(AttributeError, match="no_such_name"):
        kajenn.no_such_name
    assert set(kajenn.__all__) <= set(dir(kajenn))
