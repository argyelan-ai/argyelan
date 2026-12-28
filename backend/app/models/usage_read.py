"""When a usage reader last answered: one row per reader (``usage_reads``).

The harvester writes ``chats`` after every pass over Argyelan's own folders
and ``terminal`` after every pass over the sources outside Argyelan (only
while the usage-scope switch is on, and only when one of them could be
read). A pass that found nothing new still writes: a quiet day must not look
like a broken reader. The boxes need no row here — their ledger state
(``runtime_token_counters.updated_at``) already moves on every reading.

Only a reader id and a time; never a path or a name.
"""
from datetime import datetime

from sqlalchemy import DateTime
from sqlmodel import Column, Field, SQLModel


class UsageRead(SQLModel, table=True):
    __tablename__ = "usage_reads"

    reader: str = Field(primary_key=True, max_length=16)
    measured_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
