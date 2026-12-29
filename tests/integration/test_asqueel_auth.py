# Copyright 2026 Softwell S.r.l.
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

"""PostgreSQL contract of the authentication store."""

import asyncio
import os
import secrets
from contextlib import contextmanager
from uuid import uuid4

import httpx
import pytest

from kajenn import AsgiConfigBuilder, AsgiServer
from kajenn.auth_app import AsqueelAuthStore, AuthApplicationBase
from tests.conftest import running
from tests.external_site import write_site

if not os.environ.get("KAJENN_TEST_POSTGRES"):
    pytest.skip("requires a disposable PostgreSQL cluster", allow_module_level=True)

import psycopg  # noqa: E402
from asqueel import AsqueelDb, SqlDatabaseConfig  # noqa: E402
from kajenn_db.asqueel import AsqueelDbHandler  # noqa: E402


@contextmanager
def temporary_database():
    admin = os.environ["KAJENN_TEST_POSTGRES"]
    name = "auth_" + uuid4().hex
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
        try:
            yield psycopg.conninfo.make_conninfo(admin, dbname=name)
        finally:
            conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture
def pg_dsn():
    with temporary_database() as dsn:
        yield dsn


def model(pg_dsn):
    class Model(SqlDatabaseConfig):
        def main(self, root):
            AsqueelAuthStore.configure(
                root.db("site", implementation="postgres", conninfo=pg_dsn).packages()
            )

    return Model()


@pytest.fixture
def database(pg_dsn):
    db = AsqueelDb(model(pg_dsn))
    try:
        db.migrate()
        assert db.migration_plan()["empty"]
        yield db
    finally:
        db.close()


def test_account_and_grants(database):
    store = AsqueelAuthStore(database)
    store.save_tag({"code": "B", "parent": None, "reserved": False})
    store.save_group({"code": "ops", "tags": ["B", "A"]})
    user = {
        "identity": "person",
        "tags": ["A"],
        "groups": ["ops"],
        "primary_group": "ops",
        "status": "confirmed",
        "email": "Example@example.org",
        "external_ids": [{"iss": "issuer", "sub": "subject"}],
    }
    store.save_user(user)
    other = AsqueelAuthStore(database)
    assert other.get_user_by_external_id("issuer", "subject") == user
    assert other.get_user_by_external_id("another", "subject") is None
    assert other.get_user_list_by_email("example@example.org") == [user]
    assert other.get_user_tags("person") == ["A", "B"]
    assert other.group_list == [{"code": "ops", "tags": ["B", "A"]}]
    assert other.tag_list == [other.get_tag("B")]
    assert other.get_tag("unknown") is None
    with pytest.raises(ValueError):
        other.delete_group("ops")
    with pytest.raises(ValueError):
        other.save_user({**user, "primary_group": "other"})
    token = store.issue_token("person", "*")
    limited = store.issue_token("person", ["B"])
    assert other.verify_token(token)["tags"] == ["A", "B"]
    assert other.verify_token(limited)["tags"] == ["B"]
    store.save_group({"code": "ops", "tags": []})
    assert other.verify_token(token)["tags"] == ["A"]
    assert other.delete_token(limited.removeprefix("gak_").partition("_")[0])
    assert other.verify_token(limited) is None
    assert store.delete_user("person")
    assert not other.token_list
    assert other.delete_group("ops")
    assert other.delete_tag("B")


def test_failed_attempts(database):
    store = AsqueelAuthStore(database)
    failure = {"identity": "new", "failed_attempts": 1, "last_failed_at": 12.5}
    store.save_login_failures(failure)
    store.save_user({"identity": "new", "status": "waiting"})
    assert store.get_login_failures("new") == failure
    assert store.delete_login_failures("new")
    assert not store.delete_login_failures("new")
    store.save_login_failures(failure)
    assert store.delete_user("new")
    assert store.get_login_failures("new") is None


def test_external_account_is_unambiguous(database):
    store = AsqueelAuthStore(database)
    accounts = [{"iss": "idp", "sub": "one"}]
    user = {"identity": "alice", "status": "confirmed", "external_ids": accounts}
    store.save_user(user)
    store.save_user({**user, "tags": ["REPORTS"]})
    with pytest.raises(ValueError, match="already linked"):
        store.save_user({**user, "identity": "second"})
    assert store.get_user("second") is None
    assert store.get_user_by_external_id("idp", "one")["tags"] == ["REPORTS"]
    assert store.delete_user("alice")


def test_reopen_preserves_id_and_permissions(database, pg_dsn):
    """Opening a second database must not require a migration or broaden permissions."""
    first = AsqueelAuthStore(database)
    first.save_group({"code": "staff", "tags": ["READ"]})
    account = {
        "identity": "operator",
        "status": "confirmed",
        "groups": ["staff"],
        "primary_group": "staff",
        "external_ids": [{"iss": "https://issuer.invalid", "sub": "one"}],
    }
    first.save_user(account)
    token = first.issue_token("operator", "*")
    with psycopg.connect(pg_dsn, autocommit=True) as conn:

        def read_id():
            return conn.execute(
                'SELECT id FROM auth."user" WHERE identity=%s', ("operator",)
            ).fetchone()[0]

        before = read_id()
        other = AsqueelDb(model(pg_dsn))
        try:
            assert other.migration_plan()["empty"]
            second = AsqueelAuthStore(other)
            assert (
                second.get_user_by_external_id("https://issuer.invalid", "one")["identity"]
                == "operator"
            )
            assert second.get_user_by_external_id("https://other.invalid", "one") is None
            assert second.verify_token(token)["tags"] == ["READ"]
            second.save_user({**account, "email": "operator@example.invalid"})
            assert read_id() == before
            second.save_group({"code": "staff", "tags": []})
            assert first.verify_token(token)["tags"] == []
            assert second.delete_user("operator")
            assert first.verify_token(token) is None
            assert second.delete_group("staff")
        finally:
            other.close()


def application_model(dsn, include_auth):
    config = SqlDatabaseConfig()
    packages = config.source.db("site", implementation="postgres", conninfo=dsn).packages()
    packages.package("reports", sqlschema="reports", sqlprefix=False).table(
        "note", pkey="id").column("id")
    if include_auth:
        AsqueelAuthStore.configure(packages)
    return config


@pytest.mark.parametrize("dedicated", [False, True])
async def test_shared_or_dedicated_reopen(pg_dsn, dedicated):
    with temporary_database() as separate:
        class Recipe(AsgiConfigBuilder):
            default_config = False

            def main(self, root):
                cfg = root.configuration()
                dbs = cfg.databases(handler_class=AsqueelDbHandler)
                dbs.database(code="default", source=application_model(pg_dsn, not dedicated))
                if dedicated:
                    dbs.database(code="accounts", source=model(separate))
                auth = cfg.applications().application(
                    code="_auth", app_class=AuthApplicationBase,
                    db_name="accounts" if dedicated else None)
                auth.store(store_class=AsqueelAuthStore)

        for initial in (True, False):
            server = AsgiServer(config=Recipe)
            handler = server.database_handler("default", "asqueel_database")
            try:
                auth = server.applications["_auth"]
                assert auth.store.database is handler.asqueel_database(auth.database_name())
                for name in server.databases:
                    if initial:
                        handler.migrate(name)
                        handler.migrate(name)
                    assert handler.migration_plan(name)["empty"]
                if initial:
                    auth.store.save_user({"identity": "alice", "status": "confirmed",
                                          "tags": ["READ"]})
                assert auth.store.get_user_tags("alice") == ["READ"]
                for dsn, expected in ((pg_dsn, not dedicated), (separate, dedicated)):
                    with psycopg.connect(dsn) as conn:
                        assert conn.execute(
                            "SELECT to_regnamespace('auth') IS NOT NULL").fetchone()[0] is expected
            finally:
                await handler.close()


def test_simultaneous_external_claims(database):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    gate = Barrier(2)

    def claim(identity):
        gate.wait(timeout=10)
        try:
            AsqueelAuthStore(database).save_user({
                "identity": identity, "status": "confirmed",
                "external_ids": [{"iss": "example", "sub": "one"}]})
        except ValueError as exc:
            assert "already linked" in str(exc)
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(claim, ["one", "two"])) == [False, True]
    assert len(AsqueelAuthStore(database).user_list) == 1


REMOTE_SITE = '''
import os
from genro_routes import route
from kajenn import DbHandlerBase, RoutedApplication
from kajenn.config.templates import CONFIGURATION_TEMPLATES


class ReportHandler(DbHandlerBase):
    def add_database(self, name, params):
        self.dsn = params["dsn"]


class Worker(RoutedApplication):
    @route()
    def probe(self):
        names = list(self.server.databases)
        result = {"bindings": names, "host_secret": "AUTH_PRIVATE_DSN" in os.environ,
                  "reader_secret": "REPORT_PRIVATE_DSN" in os.environ}
        if names:
            import psycopg
            with psycopg.connect(self.server.databases["reports"].dsn, autocommit=True) as conn:
                result["count"] = conn.execute("SELECT COUNT(*) FROM reports.note").fetchone()[0]
                try:
                    conn.execute('SELECT 1 FROM auth."user" LIMIT 1')
                except psycopg.errors.InsufficientPrivilege:
                    result["denied"] = True
        return result


class Recipe(CONFIGURATION_TEMPLATES["default"]):
    def applications_section(self, cfg):
        from genro_bag.resolvers import EnvResolver
        from kajenn.auth_app import AuthApplicationBase, AsqueelAuthStore
        from kajenn_db.asqueel import AsqueelDbHandler
        from tests.integration.test_asqueel_auth import application_model
        dbs = cfg.databases(handler_class=AsqueelDbHandler)
        dbs.database(code="default", source=application_model(os.environ["AUTH_PRIVATE_DSN"], True))
        dbs.database(code="reports", handler_class=ReportHandler, dsn=EnvResolver("REPORT_PRIVATE_DSN"))
        apps = cfg.applications()
        apps.application(code="_auth", app_class=AuthApplicationBase).store(store_class=AsqueelAuthStore)
        apps.application(code="reader", app_class=Worker, db_name="reports", spawner="subprocess")
        apps.application(code="unrelated", app_class=Worker, spawner="subprocess")
'''


async def test_remote_workers_are_not_given_auth_access(pg_dsn, tmp_path, monkeypatch):
    from psycopg import sql

    owner = AsqueelDb(application_model(pg_dsn, True))
    try:
        owner.migrate()
        AsqueelAuthStore(owner).save_user({
            "identity": "admin", "status": "confirmed", "tags": ["AUTH_ADMIN"]})
    finally:
        owner.close()
    role = "reader_" + uuid4().hex
    password = secrets.token_urlsafe(24)
    reader = psycopg.conninfo.make_conninfo(pg_dsn, user=role, password=password)
    monkeypatch.setenv("AUTH_PRIVATE_DSN", pg_dsn)
    monkeypatch.setenv("REPORT_PRIVATE_DSN", reader)
    path = tmp_path / "config.py"
    write_site(path, REMOTE_SITE)
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(role), sql.Literal(password)))
        try:
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA reports TO {}").format(sql.Identifier(role)))
            conn.execute(sql.SQL("GRANT SELECT ON reports.note TO {}").format(sql.Identifier(role)))
            # A forwarded response needs a real ASGI disconnect after the request
            # body. Keep one lifespan and exercise the two actual worker processes.
            async with (
                asyncio.timeout(60),
                running(str(path)) as server,
                httpx.AsyncClient(transport=httpx.ASGITransport(app=server),
                                  base_url="https://test:8443") as client,
            ):
                assert len(set(server.kbus_pids.values())) == 2
                for code in ("reader", "unrelated"):
                    response = await client.get(f"/{code}/probe")
                    assert response.status_code == 200
                    result = response.json()
                    assert result["host_secret"] is False
                    assert result["reader_secret"] is (code == "reader")
                    if code == "reader":
                        assert result["bindings"] == ["reports"]
                        assert result["count"] == 0 and result["denied"] is True
                    else:
                        assert result["bindings"] == []
        finally:
            conn.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
