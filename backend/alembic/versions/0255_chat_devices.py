"""Devices a chat may use: access, visits, runs (docs/specs/chat-devices.md).

``device_access``: what MC needs to reach a device for chats, at most one row
per host. ``hosts`` and ``credentials`` cannot be deleted under it (RESTRICT).
``device_visits``: an ask and the window that came of it; it hangs on the host,
not on the access, so the record stays when the access goes. ``device_runs``:
one command in a visit.

Unique indexes carry the rules two requests at once could break: one open ask
and one open window per chat and device, one command at a time per device
(``holds``), and one device per machine (host key, address).

``chat_sent_messages.by_mc``: MC wrote the message in the person's name. Old
rows are false; a constant default, so Postgres does not rewrite the table. It
has no copy in the shadow schema (0236).

``hosts.devices_hidden``: the person took this host off the list of devices for
chats; it stays in the registry of the models. Existing hosts are false.

Way back: the tables and both columns go, and with them the record of visits
and runs. It is refused while a device has access: MC would forget on which
machines its keys are.

Revision ID: 0255_chat_devices
Revises: 0254_cost_by_kind
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op

revision = "0255_chat_devices"
down_revision = "0254_cost_by_kind"
branch_labels = None
depends_on = None

_TIME = sa.DateTime(timezone=True)
_NOW = sa.text("CURRENT_TIMESTAMP")
# Written out: what this migration did must not change with the model. The
# tests hold the two against each other.
_ACCESS_CHECKS = {
    "ck_device_access_system": "system IN ('windows')",
    "ck_device_access_state": "state IN ('waiting', 'ready', 'removing')",
    "ck_device_access_check_result":
        "check_result IS NULL OR check_result IN ('ok', 'off', 'closed', 'refused', 'changed')",
    "ck_device_access_ready": "state <> 'ready' OR host_key IS NOT NULL",
    "ck_device_access_setup": "(setup_hash IS NULL) = (setup_until IS NULL)",
    "ck_device_access_removing": "state <> 'removing' OR removing_since IS NOT NULL",
    "ck_device_access_removing_no_word": "state <> 'removing' OR setup_hash IS NULL",
    "ck_device_access_host_key":
        "host_key IS NULL OR (host_key LIKE 'ssh-ed25519 %' AND host_key NOT LIKE 'ssh-ed25519 % %')",
    "ck_device_access_address": "address = lower(address)",
}
_VISIT_CHECKS = {
    "ck_device_visits_state": "state IN ('asked', 'open', 'declined', 'ended', 'lapsed')",
    "ck_device_visits_wants": "wants IN ('access', 'more')",
    "ck_device_visits_span": "span IS NULL OR span IN ('hour', 'today')",
    "ck_device_visits_ended_why":
        "ended_why IS NULL OR ended_why IN ('time', 'person', 'locked', 'removed', 'key_changed', "
        "'chat_deleted', 'restored', 'unanswered', 'switched_off', 'lengthened')",
    "ck_device_visits_asked": "state <> 'asked' OR (asked_at IS NOT NULL AND ask_until IS NOT NULL)",
    "ck_device_visits_open":
        "state <> 'open' OR (span IS NOT NULL AND opened_at IS NOT NULL AND until IS NOT NULL)",
    "ck_device_visits_ended_at": "(state IN ('asked', 'open')) = (ended_at IS NULL)",
    "ck_device_visits_ended": "state <> 'ended' OR ended_why IS NOT NULL",
}
_RUN_CHECKS = {
    "ck_device_runs_state": "state IN ('running', 'ok', 'failed', 'stopped', 'unknown')",
    "ck_device_runs_running_holds": "state <> 'running' OR holds",
    "ck_device_runs_done_lets_go": "state IN ('running', 'unknown') OR NOT holds",
    "ck_device_runs_limit": "limit_s BETWEEN 1 AND 600",
}


def _checks(checks: dict[str, str]) -> list[sa.CheckConstraint]:
    return [sa.CheckConstraint(check, name=name) for name, check in checks.items()]


def _one_row_where(name: str, table: str, columns: list[str], where: str) -> None:
    op.create_index(name, table, columns, unique=True, postgresql_where=sa.text(where), sqlite_where=sa.text(where))


def upgrade() -> None:
    op.create_table(
        "device_access",
        sa.Column("host_id", sa.Uuid(), sa.ForeignKey("hosts.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("system", sa.String(20), nullable=False, server_default="windows"),
        sa.Column("address", sa.String(255), nullable=False),
        sa.Column("account", sa.String(64), nullable=False),
        sa.Column("credential_id", sa.Uuid(), sa.ForeignKey("credentials.id", ondelete="RESTRICT"), nullable=False,
                  unique=True),
        sa.Column("state", sa.String(20), nullable=False, server_default="waiting"),
        sa.Column("locked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("host_key", sa.Text(), nullable=True),
        sa.Column("host_key_at", _TIME, nullable=True),
        sa.Column("setup_hash", sa.String(64), nullable=True, unique=True),
        sa.Column("setup_until", _TIME, nullable=True),
        sa.Column("checked_at", _TIME, nullable=True),
        sa.Column("check_result", sa.String(20), nullable=True),
        sa.Column("removing_since", _TIME, nullable=True),
        sa.Column("created_at", _TIME, nullable=False, server_default=_NOW),
        sa.Column("updated_at", _TIME, nullable=False, server_default=_NOW),
        *_checks(_ACCESS_CHECKS),
        sa.UniqueConstraint("host_key", name="uq_device_access_host_key"),
    )
    _one_row_where("uq_device_access_address", "device_access", ["address"], "state <> 'removing'")
    op.create_table(
        "device_visits",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("host_id", sa.Uuid(), sa.ForeignKey("hosts.id", ondelete="SET NULL"), nullable=True),
        sa.Column("host_name", sa.String(128), nullable=False),
        sa.Column("chat_id", sa.Uuid(), sa.ForeignKey("chats.id", ondelete="SET NULL"), nullable=True),
        sa.Column("chat_title", sa.String(200), nullable=True),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("wants", sa.String(10), nullable=False, server_default="access"),
        sa.Column("why", sa.Text(), nullable=True),
        sa.Column("command", sa.Text(), nullable=True),
        sa.Column("asked_at", _TIME, nullable=True),
        sa.Column("ask_until", _TIME, nullable=True),
        sa.Column("span", sa.String(10), nullable=True),
        sa.Column("opened_at", _TIME, nullable=True),
        sa.Column("until", _TIME, nullable=True),
        sa.Column("opened_by", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("ended_at", _TIME, nullable=True),
        sa.Column("ended_why", sa.String(20), nullable=True),
        sa.Column("told_at", _TIME, nullable=True),
        sa.Column("created_at", _TIME, nullable=False, server_default=_NOW),
        *_checks(_VISIT_CHECKS),
    )
    _one_row_where("uq_device_visits_asked", "device_visits", ["host_id", "chat_id"], "state = 'asked'")
    _one_row_where("uq_device_visits_open", "device_visits", ["host_id", "chat_id"], "state = 'open'")
    op.create_index("ix_device_visits_host_created", "device_visits", ["host_id", "created_at"])
    op.create_index("ix_device_visits_state_until", "device_visits", ["state", "until"])
    op.create_table(
        "device_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("visit_id", sa.Uuid(), sa.ForeignKey("device_visits.id", ondelete="CASCADE"), nullable=False),
        sa.Column("host_id", sa.Uuid(), sa.ForeignKey("hosts.id", ondelete="SET NULL"), nullable=True),
        sa.Column("command", sa.Text(), nullable=True),
        sa.Column("limit_s", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False, server_default="running"),
        sa.Column("reason", sa.String(40), nullable=True),
        sa.Column("holds", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("holds_until", _TIME, nullable=False),
        sa.Column("pid", sa.BigInteger(), nullable=True),
        sa.Column("pid_started", sa.BigInteger(), nullable=True),
        sa.Column("started_at", _TIME, nullable=False),
        sa.Column("ended_at", _TIME, nullable=True),
        sa.Column("stop_asked_at", _TIME, nullable=True),
        sa.Column("exit_code", sa.BigInteger(), nullable=True),
        sa.Column("output", sa.Text(), nullable=True),
        sa.Column("output_cut", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("masked", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", _TIME, nullable=False, server_default=_NOW),
        *_checks(_RUN_CHECKS),
    )
    _one_row_where("uq_device_runs_holds", "device_runs", ["host_id"], "holds")
    op.create_index("ix_device_runs_visit_started", "device_runs", ["visit_id", "started_at"])
    with op.batch_alter_table("chat_sent_messages") as batch:
        batch.add_column(sa.Column("by_mc", sa.Boolean(), nullable=False, server_default=sa.false()))
    with op.batch_alter_table("hosts") as batch:
        batch.add_column(sa.Column("devices_hidden", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    if not context.is_offline_mode():
        kept = op.get_bind().execute(sa.text("SELECT count(*) FROM device_access")).scalar_one()
        if kept:
            raise RuntimeError(
                f"{kept} devices have access: going back would forget on which machines MC's keys are. "
                "Remove the access of each device first (Settings, Devices), or restore the backup from before the update."
            )
    with op.batch_alter_table("chat_sent_messages") as batch:
        batch.drop_column("by_mc")
    op.drop_table("device_runs")
    op.drop_table("device_visits")
    op.drop_table("device_access")
    with op.batch_alter_table("hosts") as batch:
        batch.drop_column("devices_hidden")
