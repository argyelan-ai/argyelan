"""Box token ledger — what a local inference box itself counted, per hour.

Insights used to see local tokens only through MC's own transcripts
(``model_usage_events``). Requests sent straight to a box's API from another
machine never show up there. The engine's Prometheus counters do see them, so
the runtime pulse (services/runtime_pulse.py) also books the counter deltas
here (services/runtime_token_ledger.py):

  runtime_token_hours     one row per host × engine × UTC hour × model:
                          prompt, cached and generated token DELTAS. The
                          model is what the box served then (``model_source``
                          says how it is known: ``engine`` its own metrics,
                          ``runtime`` the slot runtime at that moment — both
                          read when booking; ``same_hour`` / ``near`` taken
                          once from the chats on that box, migration 0253).
                          NULL = no evidence. ``uncounted``: the box
                          worked in that hour while the usage-scope switch
                          was off, so the hour is only partly counted.
  runtime_token_counters  the last counter values booked per host × engine,
                          so a backend restart neither double counts nor
                          loses tokens.

``host_id`` is a plain UUID, not a foreign key: removing a host must not erase
the history of what its box served.
"""
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Float, String, UniqueConstraint, false, text
from sqlmodel import Column, Field, SQLModel


class RuntimeTokenHour(SQLModel, table=True):
    __tablename__ = "runtime_token_hours"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    host_id: uuid.UUID = Field(index=True)
    engine: str = Field(max_length=32)
    hour: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False, index=True))
    model: str | None = Field(default=None, sa_column=Column(String(255), nullable=True))
    model_source: str | None = Field(default=None, sa_column=Column(String(16), nullable=True))
    prompt_tokens: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, server_default="0"))
    cached_tokens: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, server_default="0"))
    generated_tokens: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, server_default="0"))
    # The box worked in this hour while "count everything" was off: part of
    # the hour went uncounted (runtime_token_ledger.book_counters).
    uncounted: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    updated_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=text("CURRENT_TIMESTAMP"))
    )

    __table_args__ = (
        UniqueConstraint("host_id", "engine", "hour", "model", name="uq_runtime_token_hours_host_engine_hour_model",
                         postgresql_nulls_not_distinct=True),
    )


class RuntimeTokenCounter(SQLModel, table=True):
    __tablename__ = "runtime_token_counters"

    host_id: uuid.UUID = Field(primary_key=True)
    engine: str = Field(primary_key=True, max_length=32)
    # Last booked raw counter values; NULL = the engine does not expose it.
    last_prompt: float | None = Field(default=None, sa_column=Column(Float, nullable=True))
    last_cached: float | None = Field(default=None, sa_column=Column(Float, nullable=True))
    last_generated: float | None = Field(default=None, sa_column=Column(Float, nullable=True))
    # When this box was first seen: counting starts here, nothing before.
    first_seen_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    # The last three intervals between readings (seconds): their median is
    # the ledger's real rhythm, from which the Insights overview judges a box
    # stale.
    gap_s: float | None = Field(default=None, sa_column=Column(Float, nullable=True))
    prev_gap_s: float | None = Field(default=None, sa_column=Column(Float, nullable=True))
    prev2_gap_s: float | None = Field(default=None, sa_column=Column(Float, nullable=True))
    updated_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
