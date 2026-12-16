from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Annotated

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from nycti.memory.visibility import MemoryVisibility
from nycti.db.sqlite_schema import UTCDateTime


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    type_annotation_map = {datetime: UTCDateTime()}


# Keep column types, defaults and UTC handling identical across models. Mapped[T | None] is nullable.
AutoId = Annotated[int, mapped_column(Integer, primary_key=True, autoincrement=True)]
MessageKey = Annotated[int, mapped_column(BigInteger, primary_key=True, autoincrement=False)]
IndexedDiscordId = Annotated[int, mapped_column(BigInteger, index=True)]
Counter = Annotated[int, mapped_column(Integer, default=0)]
CreatedAt = Annotated[datetime, mapped_column(default=utcnow)]
UpdatedAt = Annotated[datetime, mapped_column(default=utcnow, onupdate=utcnow)]


class UserSettings(Base):
    __tablename__ = "user_settings"

    id: Mapped[AutoId]
    user_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    memory_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    timezone_name: Mapped[str] = mapped_column(String(64), default="America/Los_Angeles")
    personal_profile_md: Mapped[str] = mapped_column(Text, default="")
    market_watchlist: Mapped[list[str] | None] = mapped_column(JSON)
    created_at: Mapped[CreatedAt]
    updated_at: Mapped[UpdatedAt]


class Memory(Base):
    __tablename__ = "memories"

    id: Mapped[AutoId]
    guild_id: Mapped[IndexedDiscordId | None]
    channel_id: Mapped[IndexedDiscordId | None]
    user_id: Mapped[IndexedDiscordId]
    source_message_id: Mapped[int | None] = mapped_column(BigInteger)
    visibility: Mapped[str] = mapped_column(
        String(24),
        default=MemoryVisibility.PRIVATE.value,
        server_default=MemoryVisibility.PRIVATE.value,
        nullable=False,
    )
    category: Mapped[str] = mapped_column(String(32))
    memory_kind: Mapped[str] = mapped_column(
        String(24), default="fact", server_default="fact", nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(24), default="active", server_default="active", nullable=False, index=True
    )
    subject_key: Mapped[str | None] = mapped_column(String(255), index=True)
    predicate: Mapped[str | None] = mapped_column(String(64), index=True)
    object_text: Mapped[str | None] = mapped_column(Text)
    summary: Mapped[str] = mapped_column(Text)
    source_excerpt: Mapped[str | None] = mapped_column(Text)
    tags: Mapped[list[str]] = mapped_column(JSON, default=list)
    embedding: Mapped[list[float] | None] = mapped_column(JSON)
    embedding_model: Mapped[str | None] = mapped_column(String(255))
    confidence: Mapped[float] = mapped_column(Float)
    reinforcement_count: Mapped[int] = mapped_column(Integer, default=1)
    consolidation_count: Mapped[Counter]
    related_entities: Mapped[list[str] | None] = mapped_column(JSON)
    source_memory_ids: Mapped[list[int] | None] = mapped_column(JSON)
    supersedes_id: Mapped[int | None] = mapped_column(Integer, index=True)
    valid_from: Mapped[datetime | None]
    valid_until: Mapped[datetime | None]
    expires_at: Mapped[datetime | None] = mapped_column(index=True)
    last_confirmed_at: Mapped[datetime | None]
    times_retrieved: Mapped[Counter]
    last_retrieved_at: Mapped[datetime | None]
    created_at: Mapped[CreatedAt]
    updated_at: Mapped[UpdatedAt]


class MemorySnapshot(Base):
    """Legacy cache table, emptied at upgrade. Prompt views now use the current visible source rows."""

    __tablename__ = "memory_snapshots"

    scope_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    scope_type: Mapped[str] = mapped_column(String(16), index=True)
    user_id: Mapped[IndexedDiscordId | None]
    guild_id: Mapped[IndexedDiscordId | None]
    content_md: Mapped[str] = mapped_column(Text, default="")
    source_memory_ids: Mapped[list[int]] = mapped_column(JSON, default=list)
    item_count: Mapped[Counter]
    source_fingerprint: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[CreatedAt]
    updated_at: Mapped[UpdatedAt]


class ProcedureMemory(Base):
    """A generalized, guild-scoped tool-use playbook learned from successful runs."""

    __tablename__ = "procedure_memories"
    __table_args__ = (
        UniqueConstraint(
            "guild_id",
            "task_key",
            name="uq_procedure_memory_guild_task",
        ),
        Index(
            "ix_procedure_memory_guild_status_updated",
            "guild_id",
            "status",
            "updated_at",
        ),
    )

    id: Mapped[AutoId]
    guild_id: Mapped[IndexedDiscordId]
    task_key: Mapped[str] = mapped_column(String(64))
    task_pattern: Mapped[str] = mapped_column(Text)
    steps: Mapped[list[str]] = mapped_column(JSON, default=list)
    tool_names: Mapped[list[str]] = mapped_column(JSON, default=list)
    match_terms: Mapped[list[str]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(
        String(16), default="candidate", server_default="candidate", nullable=False
    )
    confidence: Mapped[float] = mapped_column(Float, default=0.5)
    success_count: Mapped[int] = mapped_column(Integer, default=1)
    success_streak: Mapped[int] = mapped_column(Integer, default=1)
    failure_count: Mapped[Counter]
    times_retrieved: Mapped[Counter]
    source_message_id: Mapped[int | None] = mapped_column(BigInteger)
    source_run_id: Mapped[str | None] = mapped_column(String(64))
    last_success_at: Mapped[datetime | None]
    last_failure_at: Mapped[datetime | None]
    last_retrieved_at: Mapped[datetime | None]
    created_at: Mapped[CreatedAt]
    updated_at: Mapped[UpdatedAt]


class UsageEvent(Base):
    __tablename__ = "usage_events"

    id: Mapped[AutoId]
    feature: Mapped[str] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(32), default="openai")
    model: Mapped[str] = mapped_column(String(128))
    guild_id: Mapped[IndexedDiscordId | None]
    channel_id: Mapped[IndexedDiscordId | None]
    user_id: Mapped[IndexedDiscordId | None]
    prompt_tokens: Mapped[Counter]
    completion_tokens: Mapped[Counter]
    total_tokens: Mapped[Counter]
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[CreatedAt]


class DailyModelTokenCounter(Base):
    """Durable UTC-day accounting for a provider/model token allowance."""

    __tablename__ = "daily_model_token_counters"

    provider: Mapped[str] = mapped_column(String(64), primary_key=True)
    model: Mapped[str] = mapped_column(String(255), primary_key=True)
    usage_day: Mapped[date] = mapped_column(Date, primary_key=True)
    daily_limit: Mapped[int] = mapped_column(BigInteger)
    consumed_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    reserved_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    provider_exhausted: Mapped[bool] = mapped_column(Boolean, default=False)
    provider_exhausted_at: Mapped[datetime | None]
    created_at: Mapped[CreatedAt]
    updated_at: Mapped[UpdatedAt]


class ModelTokenReservation(Base):
    """One durable in-flight reservation against a daily token counter."""

    __tablename__ = "model_token_reservations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["provider", "model", "usage_day"],
            [
                "daily_model_token_counters.provider",
                "daily_model_token_counters.model",
                "daily_model_token_counters.usage_day",
            ],
            ondelete="CASCADE",
        ),
        Index(
            "ix_model_token_reservation_active",
            "provider",
            "model",
            "usage_day",
            "status",
        ),
    )

    reservation_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    provider: Mapped[str] = mapped_column(String(64))
    model: Mapped[str] = mapped_column(String(255))
    usage_day: Mapped[date] = mapped_column(Date)
    reserved_tokens: Mapped[int] = mapped_column(BigInteger)
    actual_tokens: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(32), default="active")
    created_at: Mapped[CreatedAt]
    expires_at: Mapped[datetime] = mapped_column(index=True)
    finalized_at: Mapped[datetime | None]


class ToolCallEvent(Base):
    __tablename__ = "tool_call_events"

    id: Mapped[AutoId]
    tool_name: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24), default="ok")
    guild_id: Mapped[IndexedDiscordId | None]
    channel_id: Mapped[IndexedDiscordId | None]
    user_id: Mapped[IndexedDiscordId | None]
    latency_ms: Mapped[Counter]
    created_at: Mapped[CreatedAt]


class AgentStepEvent(Base):
    __tablename__ = "agent_step_events"

    id: Mapped[AutoId]
    run_id: Mapped[str] = mapped_column(String(64), index=True)
    step_index: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(24))
    feature: Mapped[str | None] = mapped_column(String(48))
    requested_model: Mapped[str | None] = mapped_column(String(255))
    active_model: Mapped[str | None] = mapped_column(String(255))
    provider: Mapped[str | None] = mapped_column(String(255))
    attempt: Mapped[Counter]
    tool_name: Mapped[str | None] = mapped_column(String(64))
    argument_hash: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str | None] = mapped_column(String(32))
    stop_reason: Mapped[str | None] = mapped_column(String(32))
    prompt_version: Mapped[str] = mapped_column(String(32))
    latency_ms: Mapped[Counter]
    prompt_tokens: Mapped[Counter]
    completion_tokens: Mapped[Counter]
    total_tokens: Mapped[Counter]
    details: Mapped[dict[str, object]] = mapped_column(JSON, default=dict)
    guild_id: Mapped[IndexedDiscordId | None]
    channel_id: Mapped[IndexedDiscordId | None]
    user_id: Mapped[IndexedDiscordId | None]
    created_at: Mapped[CreatedAt]


class AgentRunEvent(Base):
    __tablename__ = "agent_run_events"

    id: Mapped[AutoId]
    run_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    final_status: Mapped[str] = mapped_column(String(24))
    stop_reason: Mapped[str | None] = mapped_column(String(32))
    failure_reason: Mapped[str | None] = mapped_column(String(255))
    model_turn_count: Mapped[Counter]
    tool_call_count: Mapped[Counter]
    correction_count: Mapped[Counter]
    continuation_count: Mapped[Counter]
    latency_ms: Mapped[Counter]
    guild_id: Mapped[IndexedDiscordId | None]
    channel_id: Mapped[IndexedDiscordId | None]
    user_id: Mapped[IndexedDiscordId | None]
    created_at: Mapped[CreatedAt]


class MessageDebugEvent(Base):
    __tablename__ = "message_debug_events"

    id: Mapped[AutoId]
    part: Mapped[str] = mapped_column(String(64), index=True)
    guild_id: Mapped[IndexedDiscordId | None]
    channel_id: Mapped[IndexedDiscordId | None]
    user_id: Mapped[IndexedDiscordId | None]
    source_message_id: Mapped[int | None] = mapped_column(BigInteger)
    latency_ms: Mapped[Counter]
    created_at: Mapped[CreatedAt]


class Reminder(Base):
    __tablename__ = "reminders"

    id: Mapped[AutoId]
    guild_id: Mapped[IndexedDiscordId | None]
    channel_id: Mapped[IndexedDiscordId]
    user_id: Mapped[IndexedDiscordId]
    source_message_id: Mapped[int | None] = mapped_column(BigInteger)
    reminder_text: Mapped[str] = mapped_column(Text)
    remind_at: Mapped[datetime] = mapped_column(index=True)
    delivered_at: Mapped[datetime | None]
    created_at: Mapped[CreatedAt]


class AppState(Base):
    __tablename__ = "app_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[UpdatedAt]


class SchemaMigration(Base):
    __tablename__ = "schema_migrations"

    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    applied_at: Mapped[CreatedAt]


class ResponseDiagnosticSnapshotRecord(Base):
    __tablename__ = "response_diagnostic_snapshots"
    __table_args__ = (
        Index(
            "ix_response_diag_scope_expiry",
            "guild_id",
            "channel_id",
            "expires_at",
            "captured_at",
        ),
    )

    source_message_id: Mapped[MessageKey]
    guild_id: Mapped[int] = mapped_column(BigInteger)
    channel_id: Mapped[int] = mapped_column(BigInteger)
    source_user_id: Mapped[int] = mapped_column(BigInteger)
    source_message_url: Mapped[str] = mapped_column(Text)
    captured_at: Mapped[datetime]
    expires_at: Mapped[datetime] = mapped_column(index=True)
    prompt: Mapped[str] = mapped_column(Text)
    context_lines: Mapped[list[str]] = mapped_column(JSON, default=list)
    image_context_lines: Mapped[list[str]] = mapped_column(JSON, default=list)
    reply_text: Mapped[str] = mapped_column(Text)
    metrics: Mapped[dict[str, object]] = mapped_column(JSON, default=dict)


class ResponseDiagnosticMessageRecord(Base):
    __tablename__ = "response_diagnostic_messages"

    bot_message_id: Mapped[MessageKey]
    source_message_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "response_diagnostic_snapshots.source_message_id",
            ondelete="CASCADE",
        ),
        index=True,
        nullable=False,
    )


class BadBotFeedbackRecord(Base):
    """Durable archive for diagnostics explicitly flagged by a server member."""

    __tablename__ = "bad_bot_feedback"
    __table_args__ = (
        Index("ix_bad_bot_feedback_scope_created", "guild_id", "channel_id", "created_at"),
    )

    feedback_message_id: Mapped[MessageKey]
    source_message_id: Mapped[IndexedDiscordId]
    guild_id: Mapped[int] = mapped_column(BigInteger)
    channel_id: Mapped[int] = mapped_column(BigInteger)
    source_user_id: Mapped[int] = mapped_column(BigInteger)
    feedback_user_id: Mapped[int] = mapped_column(BigInteger)
    source_message_url: Mapped[str] = mapped_column(Text)
    feedback_message_url: Mapped[str] = mapped_column(Text)
    feedback_text: Mapped[str] = mapped_column(Text)
    bundle: Mapped[str] = mapped_column(Text)
    created_at: Mapped[CreatedAt]


class ChannelAlias(Base):
    __tablename__ = "channel_aliases"

    id: Mapped[AutoId]
    guild_id: Mapped[IndexedDiscordId]
    alias: Mapped[str] = mapped_column(String(64), index=True)
    channel_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[CreatedAt]


class MemberAlias(Base):
    __tablename__ = "member_aliases"

    id: Mapped[AutoId]
    guild_id: Mapped[IndexedDiscordId]
    user_id: Mapped[IndexedDiscordId]
    alias: Mapped[str] = mapped_column(String(64), index=True)
    note: Mapped[str] = mapped_column(String(180), default="")
    created_by_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[CreatedAt]


class MemberIdentity(Base):
    """Latest Discord names observed for a guild member."""

    __tablename__ = "member_identities"
    __table_args__ = (
        UniqueConstraint(
            "guild_id",
            "user_id",
            name="uq_member_identity_guild_user",
        ),
        Index("ix_member_identity_guild_updated", "guild_id", "updated_at"),
    )

    id: Mapped[AutoId]
    guild_id: Mapped[IndexedDiscordId]
    user_id: Mapped[IndexedDiscordId]
    username: Mapped[str] = mapped_column(String(64), default="")
    global_name: Mapped[str] = mapped_column(String(64), default="")
    display_name: Mapped[str] = mapped_column(String(64), default="")
    updated_at: Mapped[UpdatedAt]


class LiveBenchmarkAttemptRecord(Base):
    """One isolated attempt from an explicitly requested live-model benchmark."""

    __tablename__ = "live_benchmark_attempts"
    __table_args__ = (
        UniqueConstraint(
            "batch_id",
            "case_id",
            "attempt_index",
            name="uq_live_benchmark_batch_case_attempt",
        ),
        Index(
            "ix_live_benchmark_case_status_created",
            "case_id",
            "status",
            "created_at",
        ),
        Index(
            "ix_live_benchmark_status_created",
            "status",
            "created_at",
        ),
    )

    id: Mapped[AutoId]
    batch_id: Mapped[str] = mapped_column(String(64), index=True)
    suite_version: Mapped[str] = mapped_column(String(32))
    case_id: Mapped[str] = mapped_column(String(96))
    attempt_index: Mapped[int] = mapped_column(Integer)
    mode: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16))
    score: Mapped[float] = mapped_column(Float, default=0.0)
    max_score: Mapped[float] = mapped_column(Float, default=0.0)
    failed_checks: Mapped[list[str]] = mapped_column(JSON, default=list)
    agent_run_id: Mapped[str | None] = mapped_column(
        String(64), index=True, nullable=True
    )
    model: Mapped[str | None] = mapped_column(String(255))
    provider: Mapped[str | None] = mapped_column(String(64))
    profile: Mapped[str | None] = mapped_column(String(32))
    prompt_tokens: Mapped[Counter]
    completion_tokens: Mapped[Counter]
    total_tokens: Mapped[Counter]
    latency_ms: Mapped[Counter]
    tools_called: Mapped[list[str]] = mapped_column(JSON, default=list)
    error: Mapped[str | None] = mapped_column(Text)
    failure_artifact_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[CreatedAt]
    expires_at: Mapped[datetime] = mapped_column(index=True)


# Do not reuse deleted IDs: older receipts and memory links may still refer to them.
for table in Base.metadata.tables.values():
    primary_key = list(table.primary_key.columns)
    if len(primary_key) == 1 and type(primary_key[0].type) is Integer and primary_key[0].autoincrement:
        table.dialect_options["sqlite"]["autoincrement"] = True
