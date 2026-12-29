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

"""PostgreSQL persistence for Kajenn AuthStore, on a host-owned Asqueel database."""

from __future__ import annotations

import json
import secrets
from typing import Any

from .auth_store import AuthStore

_Record = dict[str, Any]


class AsqueelAuthStore(AuthStore):
    """Use one independent transaction per store operation, including during site startup."""

    requires_host_database = True

    def __init__(self, database: Any) -> None:
        self.database = database

    @classmethod
    def for_application(cls, application: Any) -> AsqueelAuthStore:
        """Borrow the host database. No DDL, request context or driver import."""
        name = application.database_name()
        if ":" in name and not name.startswith(f"{application.code}:"):
            raise ValueError("_auth cannot borrow another application's database")
        handler = application.server.database_handler(name, "asqueel_database")
        return cls(handler.asqueel_database(name))

    @staticmethod
    def configure(packages: Any) -> None:
        """Declare the auth package once in the site's database model."""
        auth = packages.package("auth", sqlschema="auth", sqlprefix=False)
        user = auth.table("user", pkey="id")
        user.column("id", size="22")
        user.column("identity", unique=True, notnull=True)
        user.column("status", notnull=True)
        user.column("primary_group")
        user.column("profile", dtype="jsonb", notnull=True)

        for name in ("group", "tag"):
            table = auth.table(name, pkey="code")
            table.column("code")
            table.column("attributes", dtype="jsonb", notnull=True)

        token = auth.table("token", pkey="key_id")
        token.column("key_id")
        token.column("identity", notnull=True).relation(
            "user.identity", foreign_key=True, onDelete_sql="cascade", relation_name="tokens"
        )
        token.column("all_tags", dtype="B", notnull=True)
        token.column("attributes", dtype="jsonb", notnull=True)

        # A login can fail before an account exists.
        failure = auth.table("login_failure", pkey="identity")
        failure.column("identity")
        failure.column("failed_attempts", dtype="L", notnull=True)
        failure.column("last_failed_at", dtype="R", notnull=True)

        # AuthStore permits codes before their group or tag is declared.
        for name, owner, member in (
            ("user_group", "user.identity", "group"),
            ("user_tag", "user.identity", "tag"),
            ("group_tag", "group.code", "tag"),
            ("token_tag", "token.key_id", "tag"),
        ):
            link = auth.table(name, pkey="id")
            link.column("id", size="22")
            link.column("owner", notnull=True).relation(
                owner, foreign_key=True, onDelete_sql="cascade", relation_name=name
            )
            link.column("code", notnull=True).relation(
                member + ".code", foreign_key=False, relation_name=name + "_references"
            )
            link.column("position", dtype="L", notnull=True)
            link.index("owner,position", unique=True)
            link.index("code")

    @staticmethod
    def _execute(db, statement, **params):
        cursor = db.execute(statement, params)
        try:
            return [dict(row) for row in cursor.fetchall()]
        finally:
            cursor.close()

    def _read(self, statement, **params):
        with self.database.open() as db:
            return self._execute(db, statement, **params)

    @staticmethod
    def _one(rows):
        return rows[0] if rows else None

    def _users(self, where="", **params):
        rows = self._read(
            """
            SELECT u.identity, u.status, u.primary_group, u.profile,
              ARRAY(SELECT code FROM auth.user_group WHERE owner=u.identity ORDER BY position) AS groups,
              ARRAY(SELECT code FROM auth.user_tag WHERE owner=u.identity ORDER BY position) AS tags
            FROM auth."user" u """
            + where
            + " ORDER BY u.identity",
            **params,
        )
        for row in rows:
            row.update(row.pop("profile"))
        return rows

    @property
    def user_list(self):
        return self._users()

    def get_user(self, identity):
        return self._one(self._users("WHERE u.identity=:identity", identity=identity))

    def get_user_by_external_id(self, iss, sub):
        return self._one(
            self._users(
                "WHERE u.profile->'external_ids' @> CAST(:link AS jsonb)",
                link=json.dumps([{"iss": iss, "sub": sub}]),
            )
        )

    def get_user_list_by_email(self, email):
        return self._users("WHERE lower(u.profile->>'email')=lower(:email)", email=email)

    def _replace_links(self, db, table, owner, codes):
        db.execute(f"DELETE FROM auth.{table} WHERE owner=:owner", dict(owner=owner)).close()
        for position, code in enumerate(codes):
            db.execute(
                f"INSERT INTO auth.{table} (id,owner,code,position) VALUES (:id,:owner,:code,:position)",
                dict(id=secrets.token_urlsafe(16), owner=owner, code=code, position=position),
            ).close()

    def write_user(self, record: _Record) -> None:
        profile = record.copy()
        identity = profile.pop("identity")
        groups = profile.pop("groups", [])
        tags = profile.pop("tags", [])
        status = profile.pop("status")
        primary = profile.pop("primary_group", None)
        with self.database.open() as db:
            # External identities live in the profile. Serialize link checks with
            # account writes so two concurrent logins cannot claim the same subject.
            links = profile.get("external_ids", [])
            if links:
                db.execute('LOCK TABLE auth."user" IN SHARE ROW EXCLUSIVE MODE').close()
                for link in links:
                    matches = self._execute(
                        db,
                        """
                        SELECT id FROM auth."user" WHERE identity <> :identity
                        AND profile->'external_ids' @> CAST(:link AS jsonb)""",
                        identity=identity,
                        link=json.dumps([{"iss": link["iss"], "sub": link["sub"]}]),
                    )
                    if matches:
                        raise ValueError("This external identity is already linked")
            db.execute(
                """INSERT INTO auth."user" (id,identity,status,primary_group,profile)
                VALUES (:id,:identity,:status,:primary,CAST(:profile AS jsonb))
                ON CONFLICT (identity) DO UPDATE SET status=excluded.status,
                primary_group=excluded.primary_group, profile=excluded.profile""",
                dict(
                    id=secrets.token_urlsafe(16),
                    identity=identity,
                    status=status,
                    primary=primary,
                    profile=json.dumps(profile),
                ),
            ).close()
            self._replace_links(db, "user_group", identity, groups)
            self._replace_links(db, "user_tag", identity, tags)
            db.commit()

    def _catalog(self, name, **params):
        tags = ""
        if name == "group":
            tags = ", ARRAY(SELECT code FROM auth.group_tag WHERE owner=c.code ORDER BY position) AS tags"
        where = "WHERE c.code=:code" if params else ""
        rows = self._read(
            f'SELECT c.code,c.attributes{tags} FROM auth."{name}" c {where} ORDER BY c.code',
            **params,
        )
        for row in rows:
            row.update(row.pop("attributes"))
        return rows

    @property
    def group_list(self):
        return self._catalog("group")

    @property
    def tag_list(self):
        return self._catalog("tag")

    def get_group(self, code):
        return self._one(self._catalog("group", code=code))

    def get_tag(self, code):
        return self._one(self._catalog("tag", code=code))

    def _save_code(self, name, record):
        attributes = record.copy()
        code = attributes.pop("code")
        if name == "group":
            tags = attributes.pop("tags", [])
        with self.database.open() as db:
            db.execute(
                f'''INSERT INTO auth."{name}" (code,attributes) VALUES (:code,CAST(:attrs AS jsonb))
                ON CONFLICT (code) DO UPDATE SET attributes=excluded.attributes''',
                dict(code=code, attrs=json.dumps(attributes)),
            ).close()
            if name == "group":
                self._replace_links(db, "group_tag", code, tags)
            db.commit()

    def save_group(self, record):
        self._save_code("group", record)

    def save_tag(self, record):
        self._save_code("tag", record)

    def _tokens(self, **params):
        where = "WHERE t.key_id=:key_id" if params else ""
        rows = self._read(
            """SELECT key_id,identity AS "user",all_tags,attributes,
            ARRAY(SELECT code FROM auth.token_tag WHERE owner=t.key_id ORDER BY position) AS tags
            FROM auth.token t """
            + where
            + " ORDER BY key_id",
            **params,
        )
        for row in rows:
            if row.pop("all_tags"):
                row["tags"] = "*"
            row.update(row.pop("attributes"))
        return rows

    @property
    def token_list(self):
        return self._tokens()

    def get_token(self, key_id):
        return self._one(self._tokens(key_id=key_id))

    def save_token(self, record):
        attrs = record.copy()
        key_id = attrs.pop("key_id")
        identity = attrs.pop("user")
        tags = attrs.pop("tags")
        with self.database.open() as db:
            db.execute(
                """INSERT INTO auth.token (key_id,identity,all_tags,attributes)
                VALUES (:key_id,:identity,:all_tags,CAST(:attrs AS jsonb))
                ON CONFLICT (key_id) DO UPDATE SET identity=excluded.identity,
                all_tags=excluded.all_tags,attributes=excluded.attributes""",
                dict(
                    key_id=key_id, identity=identity, all_tags=tags == "*", attrs=json.dumps(attrs)
                ),
            ).close()
            self._replace_links(db, "token_tag", key_id, [] if tags == "*" else tags)
            db.commit()

    def get_login_failures(self, identity):
        return self._one(
            self._read(
                "SELECT * FROM auth.login_failure WHERE identity=:identity", identity=identity
            )
        )

    def save_login_failures(self, record):
        with self.database.open() as db:
            db.execute(
                """INSERT INTO auth.login_failure (identity,failed_attempts,last_failed_at)
                VALUES (:identity,:failed_attempts,:last_failed_at)
                ON CONFLICT (identity) DO UPDATE SET failed_attempts=excluded.failed_attempts,
                last_failed_at=excluded.last_failed_at""",
                record,
            ).close()
            db.commit()

    def _delete(self, name, key, value):
        with self.database.open() as db:
            if name == "group":
                db.execute("LOCK TABLE auth.user_group IN SHARE MODE").close()
                members = self._execute(
                    db, "SELECT owner FROM auth.user_group WHERE code=:code", code=value
                )
                if members:
                    raise ValueError(
                        f"group {value!r} has members: " + ", ".join(r["owner"] for r in members)
                    )
            if name == "user":
                db.execute(
                    "DELETE FROM auth.login_failure WHERE identity=:value", dict(value=value)
                ).close()
            removed = self._execute(
                db, f'DELETE FROM auth."{name}" WHERE {key}=:value RETURNING {key}', value=value
            )
            db.commit()
            return bool(removed)

    def delete_login_failures(self, identity):
        return self._delete("login_failure", "identity", identity)

    def delete_user(self, identity):
        return self._delete("user", "identity", identity)

    def delete_group(self, code):
        return self._delete("group", "code", code)

    def delete_tag(self, code):
        return self._delete("tag", "code", code)

    def delete_token(self, key_id):
        return self._delete("token", "key_id", key_id)
