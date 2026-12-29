"""Model Usage Events — token/cost tracking per model × agent × harness.

Replaces the gateway-era CostEvent schema for new writes.
check_budget_warnings (cost_collector) reads from this table too; CostEvent
is retained only as a historical archive (last write 04/2026).

Data source: JSONL transcripts written by Claude Code / openclaude.
Dedup: `uuid` (UNIQUE) is the line key; `message_id` is the ANSWER key (see
ModelUsageEvent.message_id and docs/decisions/123-each-answer-counts-once.md).
"""
import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, Index, text
from sqlmodel import Column, Field, SQLModel


class ModelUsageEvent(SQLModel, table=True):
    """One answer of a model, read from a JSONL transcript.

    One row = one answer (``message_id`` and ``message_uuid`` UNIQUE).
    Idempotent: can run over the same files any number of times.
    """

    __tablename__ = "model_usage_events"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)

    # Attribution
    agent_id: uuid.UUID | None = Field(
        default=None,
        foreign_key="agents.id",
        nullable=True,
        index=True,
    )
    task_id: uuid.UUID | None = Field(
        default=None,
        foreign_key="tasks.id",
        nullable=True,
        index=True,
    )
    harness: str = Field(index=True)
    # "cli-bridge" | "host" | "sparky" | "backend-ollama" | "head-omp" | "head-claude"

    # Head runs (docs/specs/head-launcher.md): the run folder id, and whether
    # the run's runtime was local or cloud — both taken from the run's
    # spec.json at harvest time. NULL for every non-head row.
    head_run_id: str | None = Field(default=None, nullable=True, index=True)
    locality: str | None = Field(default=None, nullable=True)  # "local" | "cloud"

    # Model
    model: str = Field(index=True)
    provider: str | None = Field(default=None, nullable=True)

    # Session / message identifiers
    session_id: str = Field(index=True)
    message_uuid: str = Field(unique=True)  # top-level `uuid` from JSONL

    # Token counts
    input_tokens: int = Field(default=0)
    output_tokens: int = Field(default=0)
    cache_read_tokens: int = Field(default=0)   # cache_read_input_tokens
    cache_write_tokens: int = Field(default=0)  # cache_creation_input_tokens (5m+1h)
    # Of cache_write_tokens (the sum), the part kept for one hour; never more
    # than the sum. NULL: the source did not say (rows before 0254, every
    # source but Claude Code); 0: known to be none.
    cache_write_1h_tokens: int | None = Field(default=None, nullable=True)

    # The answer this row books: ``<message.id>|<requestId>`` of the Claude Code
    # transcript line (``<message.id>`` alone when the provider sends no
    # requestId). One answer is written as several lines with several uuids;
    # this row is the line with the highest output, kept up to date as later
    # lines arrive. NULL: rows booked before 0250 and every non-Claude-Code
    # source (omp, grok, hermes) — those keep the uuid as their only key.
    message_id: str | None = Field(default=None, nullable=True)

    # Computed cost (from model_prices at insert time)
    cost_usd: float | None = Field(default=None, nullable=True)
    # cost_usd by kind of token (ADR-127), always written together with it
    # (token_harvester.cost_columns). The written answer is cost_usd minus
    # these four, so the kinds always add up. All NULL: the split is unknown.
    cost_fresh_usd: float | None = Field(default=None, nullable=True)
    cost_cache_read_usd: float | None = Field(default=None, nullable=True)
    cost_cache_write_5m_usd: float | None = Field(default=None, nullable=True)
    cost_cache_write_1h_usd: float | None = Field(default=None, nullable=True)

    # Timestamps
    ts: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False, index=True)
    )
    harvested_at: datetime = Field(
        sa_column=Column(
            DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
        )
    )

    # Provenance
    # JSONL path for debug + re-harvest skip. Sources outside Argyelan
    # (origin "terminal") store ``terminal:<hmac>`` instead of the path, and
    # their session_id is a keyed hash as well (services/usage_scope.py).
    source_file: str = Field()
    # Where the row came from, decided when it is booked: "chat" (Argyelan's
    # chats, agents, head runs), "terminal" (sessions on this machine outside
    # Argyelan), "box" (reserved), "service" (Argyelan's own service calls).
    # NULL only for rows a migration could not place (see 0252).
    origin: str | None = Field(default=None, nullable=True)
    # The box the answer ran on (hosts.id, no foreign key: a removed host keeps
    # its history), fixed when the row is booked from the runtimes of that
    # moment (usage_scope.place_boxes). NULL: not a box, or no single box
    # serves the model. Renaming, moving or deleting a runtime later changes
    # nothing here.
    box_host_id: uuid.UUID | None = Field(default=None, nullable=True)

    __table_args__ = (
        # One row per answer, across all files and sources. Only Claude Code
        # lines carry the key; NULLs never collide.
        Index("uq_model_usage_events_message_id", "message_id", unique=True),
        Index("ix_model_usage_model_ts", "model", "ts"),
        Index("ix_model_usage_agent_ts", "agent_id", "ts"),
        Index("ix_model_usage_harness_ts", "harness", "ts"),
        Index("ix_model_usage_origin_ts", "origin", "ts"),
        CheckConstraint(
            "origin IS NULL OR origin IN ('chat', 'terminal', 'box', 'service')",
            name="ck_model_usage_events_origin",
        ),
    )


class ModelPrice(SQLModel, table=True):
    """Editable price table for model costs.

    Pattern matching via fnmatch glob. More specific patterns (higher priority)
    win. valid_from enables price history and retroactive recalculation.
    """

    __tablename__ = "model_prices"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)

    model_pattern: str = Field(index=True)  # exact or glob (claude-opus-4-*, qwen*)
    input_per_mtok: float = Field(default=0.0)   # USD / 1M input tokens
    output_per_mtok: float = Field(default=0.0)  # USD / 1M output tokens
    cache_read_per_mtok: float = Field(default=0.0)   # approx. 0.1x input
    cache_write_per_mtok: float = Field(default=0.0)  # approx. 1.25x input
    # Cache writes kept for one hour (2x input at Anthropic); NULL: the same
    # price as cache_write_per_mtok.
    cache_write_1h_per_mtok: float | None = Field(default=None, nullable=True)
    # The row holds for requests that read more than this many tokens (fresh +
    # cache read + cache write); 0: for every request.
    prompt_over_tokens: int = Field(default=0, sa_column_kwargs={"server_default": "0"})

    currency: str = Field(default="USD")
    valid_from: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    priority: int = Field(default=0, index=True)
    # Higher priority = more specific pattern wins when matching.
    # A `*` row at 0 USD is no price (match_price skips it).

    note: str | None = Field(default=None, nullable=True)


class ModelUsageHarvestState(SQLModel, table=True):
    """Persistent offset state per JSONL file (incremental harvesting).

    file_path = PK. Append-only JSONL: processed_lines lines have already
    been read. Next run starts from this line number.
    mtime skip: if mtime is unchanged → file is skipped entirely.
    """

    __tablename__ = "model_usage_harvest_state"

    file_path: str = Field(primary_key=True)
    mtime: float = Field(default=0.0)
    processed_lines: int = Field(default=0)
    updated_at: datetime = Field(
        sa_column=Column(
            DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
        )
    )


class ModelUsageRemoved(SQLModel, table=True):
    """Rows the count-once cleanup removed (scripts/count_answers_once.py).

    A copy of the removed row (same columns, original ``id``) plus why and which
    row stayed. It is the backup before every delete, and the harvester never
    books a ``message_uuid`` that stands here again. No foreign keys: the
    history of what was removed must survive the agent or task it pointed at.
    """

    __tablename__ = "model_usage_events_removed"

    id: uuid.UUID = Field(primary_key=True)
    agent_id: uuid.UUID | None = Field(default=None, nullable=True)
    task_id: uuid.UUID | None = Field(default=None, nullable=True)
    harness: str
    head_run_id: str | None = Field(default=None, nullable=True)
    locality: str | None = Field(default=None, nullable=True)
    model: str
    provider: str | None = Field(default=None, nullable=True)
    session_id: str
    message_uuid: str = Field(index=True)
    message_id: str | None = Field(default=None, nullable=True)
    input_tokens: int = Field(default=0)
    output_tokens: int = Field(default=0)
    cache_read_tokens: int = Field(default=0)
    cache_write_tokens: int = Field(default=0)
    cache_write_1h_tokens: int | None = Field(default=None, nullable=True)
    cost_usd: float | None = Field(default=None, nullable=True)
    cost_fresh_usd: float | None = Field(default=None, nullable=True)
    cost_cache_read_usd: float | None = Field(default=None, nullable=True)
    cost_cache_write_5m_usd: float | None = Field(default=None, nullable=True)
    cost_cache_write_1h_usd: float | None = Field(default=None, nullable=True)
    ts: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    harvested_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    source_file: str
    origin: str | None = Field(default=None, nullable=True)
    box_host_id: uuid.UUID | None = Field(default=None, nullable=True)
    # Why and what stayed instead.
    removed_at: datetime = Field(sa_column=Column(DateTime(timezone=True), nullable=False))
    reason: str  # "transcript" (same message_id) | "window" (no transcript: 600 s rule)
    kept_id: uuid.UUID
