"""When a usage reader last answered: one row per reader (``usage_reads``).

The harvester writes ``chats`` after every pass over Argyelan's own folders
and ``terminal`` after every pass over the sources outside Argyelan (only
while the usage-scope switch is on, and only when one of them could be
read). A pass that found nothing new still writes: a quiet day must not look
like a broken reader. ``gap_s``, ``prev_gap_s`` and ``prev2_gap_s``
are the last three intervals between passes: their median is the real rhythm,
from which ``stale`` is judged.
``armed_at``: when the switch was last turned on (``terminal`` only), so a
source just switched on is not stale before its first due pass. The boxes keep
the same three intervals on their ledger state (``runtime_token_counters``).

Two rows are marks of the harvester's own work, not readings: ``placed`` (rows
up to then have their box) and ``cost_parts`` (rows back to then have been
looked at for their cost split, services/usage_cost_parts.py).

Only a reader id and a time; never a path or a name.
"""
from datetime import datetime

from sqlalchemy import DateTime, Float
from sqlmodel import Column, Field, SQLModel


class UsageRead(SQLModel, table=True):
    __tablename__ = "usage_reads"

    reader: str = Field(primary_key=True, max_length=16)
    measured_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    gap_s: float | None = Field(default=None, sa_column=Column(Float, nullable=True))
    prev_gap_s: float | None = Field(default=None, sa_column=Column(Float, nullable=True))
    prev2_gap_s: float | None = Field(default=None, sa_column=Column(Float, nullable=True))
    armed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
