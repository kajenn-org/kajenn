"""Driver-free tests of the opt-in binding and worker configuration."""
import subprocess
import sys

import pytest
from genro_bag.resolvers import EnvResolver

from kajenn import AsgiConfigBuilder, AsgiServer, ConfigError, DbHandlerBase, RoutedApplication
from kajenn.auth_app import AsqueelAuthStore, AuthApplicationBase
from kajenn.config.transport import dump_configuration, load_configuration, variable_names


class Handler(DbHandlerBase):
    capabilities = frozenset({"asqueel_database"})

    def add_database(self, name, params):
        pass

    def asqueel_database(self, name):
        return name


class OtherHandler(Handler):
    capabilities = frozenset()


def site(selected=None, own=False, handler=Handler):
    class Recipe(AsgiConfigBuilder):
        default_config = False

        def main(self, root):
            cfg = root.configuration()
            dbs = cfg.databases(handler_class=handler)
            secret = EnvResolver("AUTH_DSN", default="private")
            dbs.database(code="default", source=object(), dsn=secret)
            dbs.database(code="dedicated", source=object(), dsn=secret)
            dbs.database(code="reports", dsn=EnvResolver("REPORT_DSN", default="read"))
            apps = cfg.applications()
            auth = apps.application(code="_auth", app_class=AuthApplicationBase, db_name=selected)
            auth.store(store_class=AsqueelAuthStore)
            if own:
                auth.databases().database(code="default", source=object(), dsn=secret)
            apps.application(code="unrelated", app_class=RoutedApplication)
            apps.application(code="reader", app_class=RoutedApplication, db_name="reports")
            apps.application(code="wrong", app_class=RoutedApplication, db_name="default")
            local = apps.application(code="local", app_class=RoutedApplication)
            local.databases().database(code="default", dsn="local-only")

    return AsgiServer(config=Recipe)


def test_no_optional_packages_loaded():
    subprocess.run([sys.executable, "-c", """
import sys
from kajenn.auth_app import AsqueelAuthStore, FileAuthStore
assert not {'asqueel', 'kajenn_db', 'psycopg'} & sys.modules.keys()
"""], check=True)


@pytest.mark.parametrize("selected, own, expected", [
    (None, False, "default"), (None, True, "_auth:default"),
    ("dedicated", True, "dedicated"), ("_auth:default", True, "_auth:default"),
])
def test_select_before_serving(selected, own, expected):
    server = site(selected, own)
    store = server.applications["_auth"].store
    assert isinstance(store, AsqueelAuthStore)
    assert store.database == expected
    assert server.config.auth_database_name == expected


def test_bad_selection_never_uses_files_or_another_database():
    with pytest.raises(LookupError, match="missing"):
        site("missing", True)
    with pytest.raises(ValueError, match="asqueel_database"):
        site(handler=OtherHandler)
    with pytest.raises(ValueError, match="another application"):
        site("local:default")


def test_only_separate_worker_bindings_travel(monkeypatch):
    monkeypatch.setenv("AUTH_DSN", "sensitive-host-value")
    config = site().config
    for code, names, variables in (
        ("unrelated", [], set()), ("reader", ["reports"], {"REPORT_DSN"}),
        ("local", ["local:default"], set()),
    ):
        payload = dump_configuration(config, code)
        assert b"sensitive-host-value" not in payload and b"AUTH_DSN" not in payload
        assert b"AsqueelAuthStore" not in payload
        assert variable_names(config, code) == variables
        received = load_configuration(payload)
        assert [d["name"] for d in received.databases()] == names
    with pytest.raises(ConfigError, match="separate database"):
        dump_configuration(config, "wrong")


def test_unbound_auth_model_cannot_be_exported():
    from kajenn.config import ConfigurationHandler

    class Recipe(AsgiConfigBuilder):
        default_config = False

        def main(self, root):
            cfg = root.configuration()
            cfg.databases(handler_class=Handler).database(code="default", dsn="host-only")
            apps = cfg.applications()
            apps.application(code="_auth", app_class=AuthApplicationBase).store(
                store_class=AsqueelAuthStore)
            apps.application(code="worker", app_class=RoutedApplication)

    config = ConfigurationHandler(Recipe)
    for project in (dump_configuration, variable_names):
        with pytest.raises(ConfigError, match="bind the _auth database"):
            project(config, "worker")


def test_database_store_rejects_connection_parameters():
    auth = AuthApplicationBase(store={"store_class": AsqueelAuthStore, "dsn": "private"})
    with pytest.raises(ValueError, match="db_name") as exc:
        auth.build_store()
    assert "private" not in str(exc.value)


def test_file_store_still_requires_storage():
    with pytest.raises(RuntimeError, match="server storage"):
        AuthApplicationBase().build_store()
