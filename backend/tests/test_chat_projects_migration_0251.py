"""Migration 0251: a chat's project on ``places``, up and down through real
alembic on SQLite; the model and the migration say the same. The switch is off
and both services pass it on."""
from __future__ import annotations

import sqlite3

import yaml

from tests.test_places_migration_0246 import REPO_ROOT, _alembic

COLUMNS = ("repo_id", "project_name", "project_branch", "base_sha", "base_at", "copy_state", "copy_reason", "copied_at", "from_chat_id",
           "unsent_files", "proposal_state", "proposal_number", "proposal_url", "proposal_sha", "proposal_files",
           "proposal_found")


def test_chat_projects_is_off_and_both_services_pass_it_on():
    from app.config import settings

    assert type(settings).model_fields["chat_projects"].default is False
    assert "CHAT_PROJECTS=false" in (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    for service in ("backend", "mc-worker"):
        assert compose["services"][service]["environment"].get("CHAT_PROJECTS") == "${CHAT_PROJECTS:-false}"


def test_up_down_and_model_matches(tmp_path):
    import sqlalchemy as sa

    from app.models.chat_place import COPY_CHECK, PROPOSAL_CHECK, ChatPlace

    path = tmp_path / "places.db"
    url = f"sqlite+aiosqlite:///{path}"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)")
    con.execute("INSERT INTO alembic_version (version_num) VALUES ('0250_count_each_answer_once')")
    con.execute("CREATE TABLE repos (id CHAR(32) PRIMARY KEY)")
    con.execute("CREATE TABLE places (id CHAR(32) PRIMARY KEY, state VARCHAR(20) NOT NULL DEFAULT 'off')")
    con.execute("INSERT INTO places (id, state) VALUES (?, 'on')", ("a" * 32,))
    con.commit()
    con.close()

    _alembic(url, "upgrade", "0251_chat_projects")
    engine = sa.create_engine(f"sqlite:///{path}")
    got = {c["name"]: c for c in sa.inspect(engine).get_columns("places")}
    assert set(got) == {"id", "state", *COLUMNS}
    for name in COLUMNS:
        col = ChatPlace.__table__.columns[name]
        assert got[name]["nullable"] is True and col.nullable is True, name
        assert got[name]["type"].compile(dialect=engine.dialect) == col.type.compile(dialect=engine.dialect), name
    with engine.connect() as c:
        ddl = c.execute(sa.text("SELECT sql FROM sqlite_master WHERE name = 'places'")).scalar_one()
        assert c.execute(sa.text(f"SELECT state, {', '.join(COLUMNS)} FROM places")).one() == ("on", *[None] * len(COLUMNS))
    assert COPY_CHECK in ddl and PROPOSAL_CHECK in ddl and "ON DELETE SET NULL" in ddl
    engine.dispose()

    _alembic(url, "downgrade", "0250_count_each_answer_once")
    con = sqlite3.connect(path)
    assert {r[1] for r in con.execute("PRAGMA table_info(places)")} == {"id", "state"}
    assert con.execute("SELECT state FROM places").fetchone() == ("on",)
    con.close()
