"""Migration 0255: the tables of "devices a chat may use", up and down through
real alembic on SQLite; the model and the migration say the same. On Postgres:
``test_chat_devices_postgres.py``."""
from __future__ import annotations

import sqlite3
from typing import Any

from tests.test_places_migration_0246 import _alembic, _run_alembic

BEFORE, THIS = "0254_cost_by_kind", "0255_chat_devices"
TABLES = ("device_access", "device_visits", "device_runs")


def _said(engine: Any) -> dict[str, Any]:
    """What the database itself says about the three tables."""
    import sqlalchemy as sa

    insp, said = sa.inspect(engine), {}
    for name in TABLES:
        said[name] = {
            "columns": [(c["name"], c["type"].compile(dialect=engine.dialect), c["nullable"], c["default"])
                        for c in insp.get_columns(name)],
            "key": insp.get_pk_constraint(name)["constrained_columns"],
            "checks": sorted((c["name"], c["sqltext"]) for c in insp.get_check_constraints(name)),
            "unique": sorted(tuple(u["column_names"]) for u in insp.get_unique_constraints(name)),
            "links": sorted((tuple(f["constrained_columns"]), f["referred_table"], f["options"].get("ondelete"))
                            for f in insp.get_foreign_keys(name)),
            "indexes": sorted((i["name"], tuple(i["column_names"]), bool(i["unique"]),
                               str(i["dialect_options"].get("sqlite_where"))) for i in insp.get_indexes(name)),
        }
    return said


def _before(path) -> str:
    """A database at the revision before, with one host and one message."""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
    con.execute("INSERT INTO alembic_version (version_num) VALUES (?)", (BEFORE,))
    for table in ("hosts", "credentials", "chats", "users"):
        con.execute(f"CREATE TABLE {table} (id CHAR(32) PRIMARY KEY)")
    con.execute("INSERT INTO hosts (id) VALUES (?)", ("b" * 32,))
    con.execute("CREATE TABLE chat_sent_messages (id CHAR(32) PRIMARY KEY, text TEXT NOT NULL)")
    con.execute("INSERT INTO chat_sent_messages (id, text) VALUES (?, 'hello')", ("a" * 32,))
    con.commit()
    con.close()
    return f"sqlite+aiosqlite:///{path}"


def test_up_down_and_model_matches(tmp_path):
    import sqlalchemy as sa

    from app.models import ChatSentMessage, Host
    from app.models.chat_device import DeviceAccess, DeviceRun, DeviceVisit

    path = tmp_path / "devices.db"
    url = _before(path)
    _alembic(url, "upgrade", THIS)
    engine = sa.create_engine(f"sqlite:///{path}")
    migrated = _said(engine)
    assert [name for name, *_ in migrated["device_runs"]["indexes"]] == [
        "ix_device_runs_visit_started", "uq_device_runs_holds"]
    for model, name in ((ChatSentMessage, "by_mc"), (Host, "devices_hidden")):
        got = {c["name"]: c for c in sa.inspect(engine).get_columns(model.__tablename__)}[name]
        col = model.__table__.columns[name]
        assert got["nullable"] is col.nullable is False, name
        assert got["type"].compile(dialect=engine.dialect) == col.type.compile(dialect=engine.dialect), name
    with engine.connect() as c:
        assert c.execute(sa.text("SELECT devices_hidden FROM hosts")).scalar_one() == 0
        assert c.execute(sa.text("SELECT text, by_mc FROM chat_sent_messages")).one() == ("hello", 0)
    engine.dispose()

    _alembic(url, "downgrade", BEFORE)
    con = sqlite3.connect(path)
    assert not {r[0] for r in con.execute("SELECT name FROM sqlite_master")} & {*TABLES}
    assert {r[1] for r in con.execute("PRAGMA table_info(chat_sent_messages)")} == {"id", "text"}
    assert [r[1] for r in con.execute("PRAGMA table_info(hosts)")] == ["id"]
    assert con.execute("SELECT id FROM hosts").fetchone() == ("b" * 32,)
    assert con.execute("SELECT text FROM chat_sent_messages").fetchone() == ("hello",)
    con.close()

    # The same three tables, made from the model this time.
    with engine.begin() as c:
        for model in (DeviceAccess, DeviceVisit, DeviceRun):
            c.execute(sa.schema.CreateTable(model.__table__))
            for index in model.__table__.indexes:
                c.execute(sa.schema.CreateIndex(index))
    modelled = _said(engine)
    engine.dispose()
    for name in TABLES:
        for what, value in modelled[name].items():
            assert migrated[name][what] == value, f"{name}: {what}"


def test_going_back_is_refused_while_a_device_has_access(tmp_path):
    path = tmp_path / "devices.db"
    url = _before(path)
    _alembic(url, "upgrade", THIS)
    con = sqlite3.connect(path)
    con.execute("INSERT INTO device_access (host_id, address, account, credential_id) VALUES (?, 'a.example', 'x', ?)",
                ("b" * 32, "c" * 32))
    con.execute("INSERT INTO device_visits (id, host_id, host_name, state, ended_at) "
                "VALUES (?, ?, 'windows-pc', 'declined', '2027-01-01')", ("d" * 32, "b" * 32))
    con.commit()
    done = _run_alembic(url, "downgrade", BEFORE)
    assert done.returncode != 0 and "1 devices have access" in done.stdout + done.stderr
    assert {r[0] for r in con.execute("SELECT name FROM sqlite_master")} >= {*TABLES}
    assert con.execute("SELECT count(*) FROM device_access").fetchone() == (1,)
    assert con.execute("SELECT version_num FROM alembic_version").fetchone() == (THIS,)
    assert con.execute("SELECT devices_hidden FROM hosts").fetchone() == (0,)
    # The record of visits alone does not stop it.
    con.execute("DELETE FROM device_access")
    con.commit()
    con.close()
    _alembic(url, "downgrade", BEFORE)
    con = sqlite3.connect(path)
    assert not {r[0] for r in con.execute("SELECT name FROM sqlite_master")} & {*TABLES}
    con.close()


def test_what_a_new_row_says_by_itself():
    """A wrong default would hide every new host, or call every message MC's."""
    from app.models import ChatSentMessage, Host
    from app.models.chat_device import DeviceAccess, DeviceRun

    for model, name, value in ((ChatSentMessage, "by_mc", False), (Host, "devices_hidden", False),
                               (DeviceAccess, "locked", False), (DeviceRun, "output_cut", False), (DeviceRun, "holds", True)):
        column = model.__table__.columns[name]
        assert getattr(model(), name) is value, name
        assert str(getattr(column.server_default.arg, "text", column.server_default.arg)).lower() == str(value).lower(), name


def test_a_run_has_no_id_of_its_own():
    """The caller names it: one id runs once."""
    from app.models.chat_device import DeviceRun

    column = DeviceRun.__table__.columns["id"]
    assert column.default is None and column.server_default is None
