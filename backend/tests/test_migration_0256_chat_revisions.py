"""Migration 0256: ``chat_revisions`` up and down through real alembic on
SQLite; the model and the migration say the same."""
from __future__ import annotations

import sqlite3

from tests.test_places_migration_0246 import _alembic, _run_alembic

BEFORE, THIS = "0255_chat_devices", "0256_chat_revisions"


def _before(path) -> str:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
    con.execute("INSERT INTO alembic_version (version_num) VALUES (?)", (BEFORE,))
    con.execute("CREATE TABLE chats (id CHAR(32) PRIMARY KEY)")
    con.execute("INSERT INTO chats (id) VALUES (?)", ("a" * 32,))
    con.commit()
    con.close()
    return f"sqlite+aiosqlite:///{path}"


def test_up_down_and_model_matches(tmp_path):
    import sqlalchemy as sa

    from app.models.chat_record import ChatRevision

    path = tmp_path / "revisions.db"
    url = _before(path)
    _alembic(url, "upgrade", THIS)
    engine = sa.create_engine(f"sqlite:///{path}")
    insp = sa.inspect(engine)
    columns = {c["name"]: c for c in insp.get_columns("chat_revisions")}
    model_columns = {c.name: c for c in ChatRevision.__table__.columns}
    assert set(columns) == set(model_columns)
    for name, col in model_columns.items():
        got = columns[name]
        assert got["nullable"] == col.nullable, name
        assert got["type"].compile(dialect=engine.dialect) == col.type.compile(dialect=engine.dialect), name
    with engine.connect() as c:
        ddl = c.execute(sa.text("SELECT sql FROM sqlite_master WHERE name = 'chat_revisions'")).scalar_one()
        assert "ck_chat_revisions_kind" in ddl and "ck_chat_revisions_state" in ddl
        assert "ix_chat_revisions_chat_created" in ddl or "ix_chat_revisions_chat_created" in {
            i["name"] for i in insp.get_indexes("chat_revisions")}
    engine.dispose()

    _alembic(url, "downgrade", BEFORE)
    con = sqlite3.connect(path)
    assert "chat_revisions" not in {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
    con.close()


def test_downgrade_refuses_while_revisions_exist(tmp_path):
    path = tmp_path / "revisions.db"
    url = _before(path)
    _alembic(url, "upgrade", THIS)
    con = sqlite3.connect(path)
    con.execute(
        "INSERT INTO chat_revisions (revision_id, chat_id, kind, attachments, state) "
        "VALUES (?, ?, 'edit', '[]', 'applied')",
        ("b" * 32, "a" * 32),
    )
    con.commit()
    done = _run_alembic(url, "downgrade", BEFORE)
    assert done.returncode != 0
    assert "revisions and 0 revision groups exist" in (done.stdout + done.stderr)
    assert con.execute("SELECT count(*) FROM chat_revisions").fetchone() == (1,)
    con.execute("DELETE FROM chat_revisions")
    con.commit()
    con.close()
    _alembic(url, "downgrade", BEFORE)
    con = sqlite3.connect(path)
    assert "chat_revisions" not in {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
    con.close()
