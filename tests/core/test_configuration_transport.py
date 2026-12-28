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

"""The configuration of one application, sent to another process.

The server writes the payload with ``dump_configuration``; another Python
process rebuilds the configuration with ``load_configuration``. That process
never sees ``config.py``. Each test compares what the two processes read.
"""

from __future__ import annotations

import os
import pickle
import subprocess
import sys
import textwrap
from typing import Any

import pytest
from genro_bag.resolvers import EnvResolver

from kajenn.config import AsgiConfigBuilder, BaseConfiguration, ConfigError, ConfigurationHandler
from kajenn.config.transport import dump_configuration, load_configuration, variable_names

MODULE = '''
from genro_builders.builder import element

from kajenn import DbHandlerBase, RoutedApplication
from kajenn.application import ApplicationGrammar


class Handler(DbHandlerBase):
    pass


class OwnHandler(DbHandlerBase):
    pass


class ShopGrammar(ApplicationGrammar):
    @element(node_label="catalog", sub_tags="shelf", collection_key="code")
    def catalog(self, title: str | None = None, page_size: int = 20):
        """The catalog."""

    @element(parent_tags="catalog", sub_tags="")
    def shelf(self, code: str, height: int = 3):
        """One shelf."""


class Shop(RoutedApplication):
    grammar = ShopGrammar


class Other(RoutedApplication):
    pass


def price(order):
    return order
'''

RECIPE = '''
import datetime
import decimal
from pathlib import Path

from genro_bag.resolvers import EnvResolver
from genro_storage import StorageManager
from transport_shop import Handler, Other, OwnHandler, Shop, price

from kajenn.config import AsgiConfigBuilder


class Recipe(AsgiConfigBuilder):
    default_config = False
    site_name = "shopsite"

    def main(self, root):
        cfg = root.configuration()
        self.site_section(cfg)
        server = cfg.server(host="0.0.0.0", port=8123, external_url="https://shop.example.com",
                            max_threads=7, debug="sql", shutdown_timeout_seconds=2.5)
        server.session(ttl=5, save_path="/secret/sessions.pickle")
        server.websocket(origins="*")
        server.tasks(enabled=True)
        server.kbus(address="wss://127.0.0.1:9/k", certfile="/secret/cert", keyfile="/secret/key")
        cfg.middleware(cors={"allow_origins": "secret-origin"})
        storage = cfg.storage(app=StorageManager, storage_key=EnvResolver("SHOP_STORAGE_KEY"))
        storage.local(name="site", base_path=".")
        storage.local(name="media", base_path="/srv/media")
        cfg.databases(handler_class=Handler).database(code="main", dsn="main-dsn")
        plugins = cfg.plugins(pydantic=True)
        plugins.plugin(code="logging", level="debug")
        plugins.plugin(code="env", enabled=False)
        cfg.openapi(title="Shop API")
        apps = cfg.applications(default="shop")
        shop = apps.application(
            code="shop", mount="store", app_class=Shop, spawner="subprocess",
            literal="5::L", pair=(1, (2, 3)), by_number={1: "one", "$class": "x"},
            day=datetime.date(2026, 1, 2), moment=datetime.datetime(2026, 1, 2, 3, 4),
            clock=datetime.time(3, 4), price=decimal.Decimal("1.50"), raw=b"\\x00\\xff",
            folder=Path("/srv/shop"), rule=price, nothing=None, kinds=[Handler, [OwnHandler]],
        )
        shop.parameters(title=EnvResolver("SHOP_TITLE"), size=3)
        shop.request(body="raw")
        shop.catalog(title="Spring").shelf(code="top")
        rules = shop.plugin_configuration(plugin="auth")
        rules.configure(route="b", rule="ADMIN")
        rules.configure(route="a", rule="USER")
        own = shop.databases(handler_class=OwnHandler)
        own.database(code="orders", dsn=EnvResolver("SHOP_DSN", default="none"))
        own.database(code="stock", dsn="stock-dsn")
        apps.application(code="other", app_class=Other, token="secret-token").parameters(
            title="secret-title")
        apps.application(code="_auth", app_class=Other, cache_ttl=77, secret="secret-auth")
'''

READS = '''
def reads(config):
    shop = "applications.shop"
    return {
        "site": config.site_kwargs(),
        "server": {name: config("server." + name, default=None) for name in (
            "external_url", "max_threads", "debug", "shutdown_timeout_seconds",
            "abort_on_fatal_boot_error")},
        "tasks": config("server.tasks.enabled"),
        "storage": config.storage_config(),
        "storage_mount": config("storage.local_1.base_path", default=None),
        "databases": config.databases(),
        "plugins": config.plugins_config(),
        "openapi": config("openapi.title"),
        "entry": config.application_entry(config.node(shop)),
        "plugin_configuration": config.plugin_configuration("shop"),
        "title": config(shop + ".parameters.title"),
        "body": config(shop + ".request.body"),
        "default_of_kajenn": config(shop + ".request.error_codes"),
        "catalog": config(shop + ".catalog.title"),
        "default_of_the_application": config(shop + ".catalog.page_size"),
        "shelf": config(shop + ".catalog.top.height"),
    }
'''

RECEIVER = '''
import pickle
import sys

from kajenn.config.transport import load_configuration

config = load_configuration(sys.stdin.buffer.read())
sys.stdout.buffer.write(pickle.dumps(answer(config)))
'''

ENVIRONMENT = {"SHOP_TITLE": "shared", "SHOP_STORAGE_KEY": "shared-key"}


@pytest.fixture(scope="module")
def folder(tmp_path_factory):
    """The folder of the importable module of the applications, on ``sys.path``."""
    path = tmp_path_factory.mktemp("transport")
    (path / "transport_shop.py").write_text(MODULE)
    sys.path.insert(0, str(path))
    yield path
    sys.path.remove(str(path))
    sys.modules.pop("transport_shop", None)


@pytest.fixture
def served(folder, tmp_path, monkeypatch) -> ConfigurationHandler:
    """The configuration of the server, read from ``config.py``."""
    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    recipe = tmp_path / "config.py"
    recipe.write_text(RECIPE)
    return ConfigurationHandler(recipe, parents=[BaseConfiguration])


def reads_of(config: ConfigurationHandler) -> dict[str, Any]:
    """``READS`` run in this process."""
    names: dict[str, Any] = {}
    exec(READS, names)
    answer: dict[str, Any] = names["reads"](config)
    return answer


def in_another_process(folder, payload: bytes, answer: str, **environment: str) -> Any:
    """``answer(config)`` run by a new Python that receives only ``payload``."""
    code = READS + textwrap.dedent(answer) + RECEIVER
    done = subprocess.run(
        [sys.executable, "-c", code], input=payload, capture_output=True, timeout=60,
        cwd=folder, env={**os.environ, **ENVIRONMENT, "PYTHONPATH": str(folder), **environment},
    )
    assert done.returncode == 0, done.stderr.decode()
    return pickle.loads(done.stdout)


def one_application(app_class: Any, **attributes: Any) -> ConfigurationHandler:
    """A configuration with the application ``alfa`` of ``app_class`` alone."""

    class Recipe(AsgiConfigBuilder):
        default_config = False

        def main(self, root):
            root.configuration().applications().application(
                code="alfa", app_class=app_class, **attributes)

    return ConfigurationHandler(Recipe, parents=[BaseConfiguration])


def test_the_process_reads_what_the_server_reads(folder, served):
    received = in_another_process(
        folder, dump_configuration(served, "shop"), "answer = reads")
    expected = reads_of(served)
    for section, value in expected.items():
        assert received[section] == value, section
    assert repr(received) == repr(expected)


def test_a_resolver_reads_the_environment_of_the_process(folder, served):
    title, orders, key = in_another_process(
        folder, dump_configuration(served, "shop"),
        """
        def answer(config):
            orders = [d for d in config.databases() if d["name"] == "shop:orders"][0]
            return (config("applications.shop.parameters.title"), orders["params"]["dsn"],
                    config.storage_config()[1])
        """,
        SHOP_TITLE="mine", SHOP_DSN="my-dsn", SHOP_STORAGE_KEY="my-key")
    assert (title, orders, key) == ("mine", "my-dsn", "my-key")


def test_the_payload_does_not_hold_the_value_of_a_resolver(served, monkeypatch):
    monkeypatch.setenv("SHOP_TITLE", "value-in-the-server")
    assert b"value-in-the-server" not in dump_configuration(served, "shop")


def test_the_process_does_not_receive_the_rest(folder, served):
    payload = dump_configuration(served, "shop")
    assert b"secret" not in payload
    found = in_another_process(
        folder, payload,
        """
        PATHS = ["applications.default", "applications.other.parameters.title",
                 "applications._auth.secret", "middleware.cors", "server.host", "server.port",
                 "server.kbus.keyfile", "server.kbus.address", "server.session.ttl",
                 "server.websocket.origins"]

        def answer(config):
            return {path: config(path, default=None) for path in PATHS}
        """)
    assert set(found.values()) == {None}


def test_the_lifetime_of_the_credential_cache_travels_apart(folder, served):
    ttl = in_another_process(
        folder, dump_configuration(served, "shop"),
        "answer = lambda config: config.credential_cache_ttl")
    assert ttl == 77


def test_without_auth_the_lifetime_is_not_declared(folder):
    from transport_shop import Shop

    config = load_configuration(dump_configuration(one_application(Shop), "alfa"))
    assert config.credential_cache_ttl is None


def test_the_storage_library_loads_at_the_first_read_of_the_section(folder, served):
    before, after = in_another_process(
        folder, dump_configuration(served, "shop"),
        """
        import sys

        def answer(config):
            config("applications.shop.parameters.title")
            before = "genro_storage" in sys.modules
            config.storage_config()
            return before, "genro_storage" in sys.modules
        """)
    assert (before, after) == (False, True)


def test_the_payload_follows_the_live_configuration(folder, served):
    from transport_shop import Shop

    applications = served.node("applications").value
    applications.application(code="added", app_class=Shop).parameters(title="late")
    config = load_configuration(dump_configuration(served, "added"))
    assert config("applications.added.parameters.title") == "late"
    assert config.node("applications.shop") is None


def test_a_class_written_in_the_recipe_is_an_error_that_names_it(tmp_path):
    recipe = tmp_path / "config.py"
    recipe.write_text(textwrap.dedent("""
        from kajenn import RoutedApplication
        from kajenn.config import AsgiConfigBuilder

        class Local(RoutedApplication):
            pass

        class Recipe(AsgiConfigBuilder):
            default_config = False
            def main(self, root):
                root.configuration().applications().application(code="alfa", app_class=Local)
    """))
    config = ConfigurationHandler(recipe, parents=[BaseConfiguration])
    with pytest.raises(ConfigError) as refused:
        dump_configuration(config, "alfa")
    assert "Local" in str(refused.value)
    assert "applications.alfa.app_class" in str(refused.value)


def test_a_class_written_in_a_function_is_an_error(folder):
    from transport_shop import Shop

    class Inner(Shop):
        pass

    with pytest.raises(ConfigError, match="Inner"):
        dump_configuration(one_application(Inner), "alfa")


def test_a_class_of_the_main_script_is_an_error(folder):
    """The main script of the other process is another file."""
    from transport_shop import Shop

    main = type("InMain", (Shop,), {"__module__": "__main__"})
    sys.modules["__main__"].InMain = main
    try:
        with pytest.raises(ConfigError, match="InMain"):
            dump_configuration(one_application(main), "alfa")
    finally:
        del sys.modules["__main__"].InMain


@pytest.mark.parametrize("value", [object(), {1, 2}, lambda: 1, [{"deep": object()}]])
def test_a_value_that_cannot_travel_is_an_error_that_names_the_attribute(folder, value):
    from transport_shop import Shop

    with pytest.raises(ConfigError, match=r"applications\.alfa\.engine"):
        dump_configuration(one_application(Shop, engine=value), "alfa")


def test_an_error_does_not_show_the_value(folder):
    from transport_shop import Shop

    class Secret:
        def __repr__(self):
            return "the-password"

    with pytest.raises(ConfigError) as refused:
        dump_configuration(one_application(Shop, engine=Secret()), "alfa")
    assert "the-password" not in str(refused.value)


def test_an_unknown_application_is_an_error(served):
    for read in (dump_configuration, variable_names):
        with pytest.raises(ConfigError, match="missing"):
            read(served, "missing")


@pytest.mark.parametrize("value", [
    {"resolver": "test"}, ["resolver", 42], ("resolver", "abc"), [{"a": {"resolver": None}}],
    ["resolver", ["genro_bag.resolvers.env_resolver:EnvResolver", ["tuple", ["FORGED"]],
                  ["dict", []]]],
    {"reference": "os:getcwd", "dict": [1], "list": (2,)},
])
def test_a_value_that_looks_like_the_payload_is_only_a_value(folder, value):
    from transport_shop import Shop

    config = one_application(Shop, custom=value)
    assert variable_names(config, "alfa") == set()
    received = load_configuration(dump_configuration(config, "alfa"))
    assert repr(received.node("applications.alfa").attr["custom"]) == repr(value)


def test_the_variables_are_those_of_the_resolvers_sent(served, folder, monkeypatch):
    from transport_shop import Shop

    # SHOP_DSN is not set. The branch of another application adds nothing.
    monkeypatch.delenv("SHOP_DSN", raising=False)
    applications = served.node("applications").value
    applications.application(code="nested", app_class=Shop, custom={
        "resolver": [EnvResolver("NESTED"), (EnvResolver("NESTED"),)]})
    shared = {"SHOP_STORAGE_KEY"}
    assert variable_names(served, "shop") == shared | {"SHOP_TITLE", "SHOP_DSN"}
    assert variable_names(served, "nested") == shared | {"NESTED"}


def test_login_settings_are_public_links_only(served):
    assert load_configuration(dump_configuration(served, "shop")).login_settings is None
    urls = {"dialogUrl": "/id/login", "logoutUrl": "/id/logout"}
    payload = dump_configuration(served, "shop", login_settings={**urls, "secret": "private-marker"})
    assert b"private-marker" not in payload and b"secret-auth" not in payload
    received = load_configuration(payload)
    assert received.login_settings == urls
    assert received.login_settings is not received.login_settings
    assert received.node("applications._auth") is None


def test_login_settings_reject_invalid_links_without_logging_the_value(served):
    with pytest.raises(ConfigError, match="dialogUrl") as error:
        dump_configuration(served, "shop", login_settings={"dialogUrl": ["private-marker"]})
    assert "private-marker" not in str(error.value)
