"""Migration 0256: ``chat_revisions`` up and down through real alembic on
SQLite; the model and the migration say the same. Going back only refuses
while entries really lie aside under a revision; revision rows alone do not
stop it, and ``-x drop_revisions=yes`` drops them deliberately."""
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
    con.execute("CREATE TABLE chat_moves (id CHAR(32) PRIMARY KEY, chat_id CHAR(32), direction VARCHAR(20))")
    con.execute("CREATE TABLE chat_set_aside (move_id CHAR(32), id CHAR(32) PRIMARY KEY, chat_id CHAR(32))")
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
        assert "ix_chat_revisions_session" in {
            i["name"] for i in insp.get_indexes("chat_revisions")}
    engine.dispose()

    _alembic(url, "downgrade", BEFORE)
    con = sqlite3.connect(path)
    assert "chat_revisions" not in {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
    con.close()


def test_rows_alone_do_not_stop_the_downgrade(tmp_path):
    path = tmp_path / "revisions.db"
    url = _before(path)
    _alembic(url, "upgrade", THIS)
    con = sqlite3.connect(path)
    con.execute(
        "INSERT INTO chat_revisions (revision_id, chat_id, kind, attachments, state) "
        "VALUES (?, ?, 'edit', '[]', 'applied')",
        ("b" * 32, "a" * 32),
    )
    con.execute("INSERT INTO chat_moves (id, chat_id, direction) VALUES (?, ?, 'revision')", ("c" * 32, "a" * 32))
    con.commit()
    con.close()
    _alembic(url, "downgrade", BEFORE)
    con = sqlite3.connect(path)
    assert "chat_revisions" not in {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
    con.close()


def test_aside_under_a_revision_stops_the_downgrade_until_dropped(tmp_path):
    path = tmp_path / "revisions.db"
    url = _before(path)
    _alembic(url, "upgrade", THIS)
    con = sqlite3.connect(path)
    con.execute("INSERT INTO chat_moves (id, chat_id, direction) VALUES (?, ?, 'revision')", ("c" * 32, "a" * 32))
    con.execute("INSERT INTO chat_set_aside (move_id, id, chat_id) VALUES (?, ?, ?)",
                ("c" * 32, "d" * 32, "a" * 32))
    con.commit()
    done = _run_alembic(url, "downgrade", BEFORE)
    assert done.returncode != 0
    out = done.stdout + done.stderr
    assert "1 entries" in out and "drop_revisions=yes" in out and "lost from sight" in out
    assert "Undo " not in out
    assert con.execute("SELECT count(*) FROM chat_set_aside").fetchone() == (1,)
    assert con.execute("SELECT count(*) FROM chat_moves").fetchone() == (1,)
    con.close()

    done = _run_alembic(url, "-x", "drop_revisions=yes", "downgrade", BEFORE)
    assert done.returncode == 0, done.stderr[-2000:]
    assert "1 entries" in (done.stdout + done.stderr) and "lost from sight" in (done.stdout + done.stderr)
    con = sqlite3.connect(path)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
    assert "chat_revisions" not in tables
    assert con.execute("SELECT count(*) FROM chat_set_aside").fetchone() == (0,)
    assert con.execute("SELECT count(*) FROM chat_moves").fetchone() == (0,)
    con.close()
