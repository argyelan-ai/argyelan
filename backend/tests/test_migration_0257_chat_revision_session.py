"""Migration 0257: ``chat_revisions.session_id`` up and down through real
alembic on SQLite; the model and the migration say the same."""
from __future__ import annotations

import sqlite3

from tests.test_places_migration_0246 import _alembic

BEFORE, THIS = "0256_chat_revisions", "0257_chat_revision_session"


def test_up_down_and_model_matches(tmp_path):
    import sqlalchemy as sa

    from app.models.chat_record import ChatRevision

    path = tmp_path / "session.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
    con.execute("INSERT INTO alembic_version (version_num) VALUES (?)", (BEFORE,))
    con.execute("CREATE TABLE chat_revisions ("
                "revision_id CHAR(32) PRIMARY KEY, chat_id CHAR(32), kind VARCHAR(20), "
                "anchor_key VARCHAR(300), anchor_ref VARCHAR(200), leaf_before VARCHAR(200), "
                "new_message_id VARCHAR(200), text TEXT, attachments JSON, state VARCHAR(20), "
                "why VARCHAR(40), undone_by CHAR(32), created_at DATETIME, applied_at DATETIME)")
    con.execute("CREATE TABLE chat_set_aside (move_id CHAR(32), id CHAR(32) PRIMARY KEY, "
                "session_id CHAR(32), source_key VARCHAR(300))")
    con.execute("INSERT INTO chat_revisions (revision_id, chat_id, kind) VALUES (?, ?, 'edit')",
                ("b" * 32, "a" * 32))
    con.execute("INSERT INTO chat_set_aside (move_id, id, session_id, source_key) VALUES (?, ?, ?, 'msg:m')",
                ("b" * 32, "c" * 32, "d" * 32))
    con.commit()
    con.close()
    url = f"sqlite+aiosqlite:///{path}"
    _alembic(url, "upgrade", THIS)
    engine = sa.create_engine(f"sqlite:///{path}")
    insp = sa.inspect(engine)
    got = {c["name"]: c for c in insp.get_columns("chat_revisions")}["session_id"]
    col = ChatRevision.__table__.columns["session_id"]
    assert got["nullable"] == col.nullable is True
    assert got["type"].compile(dialect=engine.dialect) == col.type.compile(dialect=engine.dialect)
    assert "ix_chat_revisions_session" in {i["name"] for i in insp.get_indexes("chat_revisions")}
    with engine.connect() as c:
        assert c.execute(sa.text("SELECT session_id FROM chat_revisions")).scalar_one() == "d" * 32
    engine.dispose()
    _alembic(url, "downgrade", BEFORE)
    con = sqlite3.connect(path)
    assert "session_id" not in {r[1] for r in con.execute("PRAGMA table_info(chat_revisions)")}
    con.close()
