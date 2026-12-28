"""Optional synthetic integration check for a Kajenn session and SQL permissions."""

import os
from contextlib import closing
from uuid import uuid4

import pytest

from kajenn.session import Avatar
from kajenn.session.store import MemorySessionStore


@pytest.mark.skipif(not os.getenv("KAJENN_TEST_POSTGRES"), reason="requires disposable PostgreSQL")
def test_session_and_workspace_grant():
    """Token renewal preserves the grant. Revocation affects only its workspace."""
    from asqueel import AsqueelDb, SqlDatabaseConfig

    schema = "trial_" + uuid4().hex
    config = SqlDatabaseConfig()
    db = config.source.db("trial", implementation="postgres", conninfo=os.environ["KAJENN_TEST_POSTGRES"])
    package = db.packages().package("trial", sqlschema=schema, sqlprefix=False)
    grants = package.table("permissions", pkey="workspace")
    for field in ("workspace", "principal", "device"):
        grants.column(field, "T")
    owner = AsqueelDb(config)
    sessions = MemorySessionStore()
    session = sessions.create(Avatar("alice"))
    other = sessions.create(Avatar("bob"))

    def allowed(token, workspace, device):
        current = sessions.get_by_token(token)
        if current is None or current.avatar() is None:
            return False
        with closing(owner.open()) as context:
            rows = context.table("trial.permissions").query(
                columns="$workspace",
                where="$principal=:who AND $workspace=:space AND $device=:device",
                who=current.avatar().identity, space=workspace, device=device,
            ).fetch()
            return bool(rows)

    try:
        owner.migrate()
        with closing(owner.open()) as context:
            for workspace in ("one", "two"):
                context.table("trial.permissions").insert(
                    dict(workspace=workspace, principal="alice", device="tablet")
                )
            context.commit()
        old = session.token
        assert allowed(old, "one", "tablet")
        assert not allowed(other.token, "one", "tablet")
        assert not allowed(old, "one", "unknown")
        sessions.renew_token(session)
        assert not allowed(old, "one", "tablet")
        assert allowed(session.token, "one", "tablet")
        with closing(owner.open()) as context:
            context.execute(f'DELETE FROM "{schema}".permissions WHERE workspace=:key', {"key": "one"})
            context.commit()
        assert not allowed(session.token, "one", "tablet")
        assert allowed(session.token, "two", "tablet")
        sessions.delete(session.id)
        assert not allowed(session.token, "two", "tablet")
    finally:
        owner.close()
