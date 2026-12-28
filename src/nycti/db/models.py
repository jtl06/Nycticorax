from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Annotated

from sqlalchemy import (
    BigInteger,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from nycti.memory.visibility import MemoryVisibility
from nycti.db.sqlite_schema import UTCDateTime
from nycti.timezones import DEFAULT_TIMEZONE_NAME


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    type_annotation_map = {
        datetime: UTCDateTime(), str: Text,
        list[str]: JSON, list[int]: JSON, list[float]: JSON, dict[str, object]: JSON,
    }


# Keep column types, defaults and UTC handling identical across models. Mapped[T | None] is nullable.
AutoId = Annotated[int, mapped_column(Integer, primary_key=True, autoincrement=True)]
MessageKey = Annotated[int, mapped_column(BigInteger, primary_key=True, autoincrement=False)]
BigInt = Annotated[int, mapped_column(BigInteger)]
IndexedDiscordId = Annotated[int, mapped_column(BigInteger, index=True)]
Counter = Annotated[int, mapped_column(default=0)]
CreatedAt = Annotated[datetime, mapped_column(default=utcnow)]
UpdatedAt = Annotated[datetime, mapped_column(default=utcnow, onupdate=utcnow)]
StringList = Annotated[list[str], mapped_column(default=list)]
Str32 = Annotated[str, mapped_column(String(32))]
Str64 = Annotated[str, mapped_column(String(64))]
Str255 = Annotated[str, mapped_column(String(255))]
IndexedStr64 = Annotated[str, mapped_column(String(64), index=True)]


# Never reuse generated IDs referenced by older receipts or memory links.
_AUTOINCREMENT = {"sqlite_autoincrement": True}


class _Row(Base):
    __abstract__ = True
    __table_args__: dict[str, bool] | tuple[object, ...] = _AUTOINCREMENT
    id: Mapped[AutoId] = mapped_column(sort_order=-1)


class _Timestamps:
    created_at: Mapped[CreatedAt]
    updated_at: Mapped[UpdatedAt]


def _label(default: str, length: int = 24, *, index: bool | None = None) -> Mapped[str]:
    return mapped_column(String(length), default=default, server_default=default, index=index)


class UserSettings(_Timestamps, _Row):
    __tablename__ = "user_settings"

    user_id: Mapped[IndexedDiscordId] = mapped_column(unique=True)
    memory_enabled: Mapped[bool] = mapped_column(default=False)
    timezone_name: Mapped[Str64] = mapped_column(default=DEFAULT_TIMEZONE_NAME)
    personal_profile_md: Mapped[str] = mapped_column(default="")
    market_watchlist: Mapped[list[str] | None]


class Memory(_Timestamps, _Row):
    __tablename__ = "memories"

    guild_id: Mapped[IndexedDiscordId | None]
    channel_id: Mapped[IndexedDiscordId | None]
    user_id: Mapped[IndexedDiscordId]
    source_message_id: Mapped[BigInt | None]
    visibility: Mapped[str] = _label(MemoryVisibility.PRIVATE.value)
    category: Mapped[Str32]
    memory_kind: Mapped[str] = _label("fact")
    status: Mapped[str] = _label("active", index=True)
    subject_key: Mapped[Str255 | None] = mapped_column(index=True)
    predicate: Mapped[IndexedStr64 | None]
    object_text: Mapped[str | None]
    summary: Mapped[str]
    source_excerpt: Mapped[str | None]
    tags: Mapped[StringList]
    embedding: Mapped[list[float] | None]
    embedding_model: Mapped[Str255 | None]
    confidence: Mapped[float]
    reinforcement_count: Mapped[int] = mapped_column(default=1)
    consolidation_count: Mapped[Counter]
    related_entities: Mapped[list[str] | None]
    source_memory_ids: Mapped[list[int] | None]
    supersedes_id: Mapped[int | None] = mapped_column(index=True)
    valid_from: Mapped[datetime | None]
    valid_until: Mapped[datetime | None]
    expires_at: Mapped[datetime | None] = mapped_column(index=True)
    last_confirmed_at: Mapped[datetime | None]
    times_retrieved: Mapped[Counter]
    last_retrieved_at: Mapped[datetime | None]


class MemorySnapshot(_Timestamps, Base):
    """Legacy cache table, emptied at upgrade. Prompt views now use the current visible source rows."""

    __tablename__ = "memory_snapshots"

    scope_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    scope_type: Mapped[str] = mapped_column(String(16), index=True)
    user_id: Mapped[IndexedDiscordId | None]
    guild_id: Mapped[IndexedDiscordId | None]
    content_md: Mapped[str] = mapped_column(default="")
    source_memory_ids: Mapped[list[int]] = mapped_column(default=list)
    item_count: Mapped[Counter]
    source_fingerprint: Mapped[Str64]


class ProcedureMemory(_Timestamps, _Row):
    """A method, either guild-scoped or explicitly taught by one opted-in member."""

    __tablename__ = "procedure_memories"
    __table_args__ = (
        UniqueConstraint("guild_id", "task_key", name="uq_procedure_memory_guild_task"),
        Index("ix_procedure_memory_guild_status_updated", "guild_id", "status", "updated_at"),
        _AUTOINCREMENT,
    )

    guild_id: Mapped[IndexedDiscordId]
    owner_settings_id: Mapped[int | None]  # Null for shared procedures. Never part of the recipe.
    task_key: Mapped[Str64]
    task_pattern: Mapped[str]
    steps: Mapped[StringList]
    tool_names: Mapped[StringList]
    match_terms: Mapped[StringList]
    status: Mapped[str] = _label("candidate", 16)
    confidence: Mapped[float] = mapped_column(default=0.5)
    success_count: Mapped[int] = mapped_column(default=1)
    success_streak: Mapped[int] = mapped_column(default=1)
    failure_count: Mapped[Counter]
    times_retrieved: Mapped[Counter]
    source_message_id: Mapped[BigInt | None]
    source_run_id: Mapped[Str64 | None]
    last_success_at: Mapped[datetime | None]
    last_failure_at: Mapped[datetime | None]
    last_retrieved_at: Mapped[datetime | None]


class _Event(_Row):
    """Event-specific fields precede the scope; trailing metrics stay before created_at."""

    __abstract__ = True
    guild_id: Mapped[IndexedDiscordId | None]
    channel_id: Mapped[IndexedDiscordId | None]
    user_id: Mapped[IndexedDiscordId | None]
    created_at: Mapped[CreatedAt] = mapped_column(sort_order=2)


class UsageEvent(_Event):
    __tablename__ = "usage_events"

    feature: Mapped[Str32]
    provider: Mapped[Str32] = mapped_column(default="openai")
    model: Mapped[str] = mapped_column(String(128))
    prompt_tokens: Mapped[Counter] = mapped_column(sort_order=1)
    completion_tokens: Mapped[Counter] = mapped_column(sort_order=1)
    total_tokens: Mapped[Counter] = mapped_column(sort_order=1)
    estimated_cost_usd: Mapped[float] = mapped_column(default=0.0, sort_order=1)


class DailyModelTokenCounter(_Timestamps, Base):
    """Durable UTC-day accounting for a provider/model token allowance."""

    __tablename__ = "daily_model_token_counters"

    provider: Mapped[Str64] = mapped_column(primary_key=True)
    model: Mapped[Str255] = mapped_column(primary_key=True)
    usage_day: Mapped[date] = mapped_column(primary_key=True)
    daily_limit: Mapped[BigInt]
    consumed_tokens: Mapped[BigInt] = mapped_column(default=0)
    reserved_tokens: Mapped[BigInt] = mapped_column(default=0)
    provider_exhausted: Mapped[bool] = mapped_column(default=False)
    provider_exhausted_at: Mapped[datetime | None]


class ModelTokenReservation(Base):
    """One durable in-flight reservation against a daily token counter."""

    __tablename__ = "model_token_reservations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["provider", "model", "usage_day"],
            [DailyModelTokenCounter.provider, DailyModelTokenCounter.model, DailyModelTokenCounter.usage_day],
            ondelete="CASCADE",
        ),
        Index("ix_model_token_reservation_active", "provider", "model", "usage_day", "status"),
    )

    reservation_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    provider: Mapped[Str64]
    model: Mapped[Str255]
    usage_day: Mapped[date]
    reserved_tokens: Mapped[BigInt]
    actual_tokens: Mapped[BigInt | None]
    status: Mapped[Str32] = mapped_column(default="active")
    created_at: Mapped[CreatedAt]
    expires_at: Mapped[datetime] = mapped_column(index=True)
    finalized_at: Mapped[datetime | None]


class ToolCallEvent(_Event):
    __tablename__ = "tool_call_events"

    tool_name: Mapped[Str64]
    status: Mapped[str] = mapped_column(String(24), default="ok")
    latency_ms: Mapped[Counter] = mapped_column(sort_order=1)


class AgentStepEvent(_Event):
    __tablename__ = "agent_step_events"

    run_id: Mapped[IndexedStr64]
    step_index: Mapped[int]
    state: Mapped[str] = mapped_column(String(24))
    feature: Mapped[str | None] = mapped_column(String(48))
    requested_model: Mapped[Str255 | None]
    active_model: Mapped[Str255 | None]
    provider: Mapped[Str255 | None]
    attempt: Mapped[Counter]
    tool_name: Mapped[Str64 | None]
    argument_hash: Mapped[Str64 | None]
    status: Mapped[Str32 | None]
    stop_reason: Mapped[Str32 | None]
    prompt_version: Mapped[Str32]
    latency_ms: Mapped[Counter]
    prompt_tokens: Mapped[Counter]
    completion_tokens: Mapped[Counter]
    total_tokens: Mapped[Counter]
    details: Mapped[dict[str, object]] = mapped_column(default=dict)


class AgentRunEvent(_Event):
    __tablename__ = "agent_run_events"

    run_id: Mapped[IndexedStr64] = mapped_column(unique=True)
    final_status: Mapped[str] = mapped_column(String(24))
    stop_reason: Mapped[Str32 | None]
    failure_reason: Mapped[Str255 | None]
    model_turn_count: Mapped[Counter]
    tool_call_count: Mapped[Counter]
    correction_count: Mapped[Counter]
    continuation_count: Mapped[Counter]
    latency_ms: Mapped[Counter]


class MessageDebugEvent(_Event):
    __tablename__ = "message_debug_events"

    part: Mapped[IndexedStr64]
    source_message_id: Mapped[BigInt | None] = mapped_column(sort_order=1)
    latency_ms: Mapped[Counter] = mapped_column(sort_order=1)


class Reminder(_Row):
    __tablename__ = "reminders"

    guild_id: Mapped[IndexedDiscordId | None]
    channel_id: Mapped[IndexedDiscordId]
    user_id: Mapped[IndexedDiscordId]
    source_message_id: Mapped[BigInt | None]
    reminder_text: Mapped[str]
    remind_at: Mapped[datetime] = mapped_column(index=True)
    delivered_at: Mapped[datetime | None]
    created_at: Mapped[CreatedAt]


class MarketWatch(_Row):
    __tablename__ = "market_watches"
    __table_args__ = (
        Index("uq_open_condition", "guild_id", "channel_id", "user_id", "kind", "symbol",
              "comparison", "target", unique=True, sqlite_where=text("status = 'open'")),
        Index("uq_open_prediction", "guild_id", "channel_id", "user_id", "symbol",
              unique=True, sqlite_where=text("status = 'open' AND kind = 'prediction'")),
        _AUTOINCREMENT,
    )

    guild_id: Mapped[BigInt]
    channel_id: Mapped[BigInt]
    user_id: Mapped[BigInt]
    kind: Mapped[Str32]
    symbol: Mapped[Str32]
    comparison: Mapped[Str32]
    target: Mapped[Str32]  # Canonical decimal string, not a rounded floating-point threshold.
    start_day: Mapped[date]
    through: Mapped[date]
    created_at: Mapped[CreatedAt]
    checked_day: Mapped[date | None]
    status: Mapped[str] = _label("open", index=True)
    resolved_at: Mapped[datetime | None]
    result: Mapped[str | None]


class PageWatch(_Row):
    """A confirmed, one-shot public page condition. Never retain page content."""
    __tablename__ = "page_watches"
    __table_args__ = (
        UniqueConstraint("guild_id", "channel_id", "user_id", "url", "event"),
        _AUTOINCREMENT,
    )

    guild_id: Mapped[BigInt]
    channel_id: Mapped[BigInt]
    user_id: Mapped[BigInt]
    url: Mapped[str]
    event: Mapped[str]
    seen: Mapped[StringList]
    interval_minutes: Mapped[int]
    next_check: Mapped[datetime] = mapped_column(index=True)
    expires_at: Mapped[datetime]
    reviews: Mapped[Counter]


class AppState(Base):
    __tablename__ = "app_state"

    key: Mapped[Str64] = mapped_column(primary_key=True)
    value: Mapped[str]
    updated_at: Mapped[UpdatedAt]


class SchemaMigration(Base):
    __tablename__ = "schema_migrations"

    name: Mapped[str] = mapped_column(String(128), primary_key=True)
    applied_at: Mapped[CreatedAt]


class ResponseDiagnosticSnapshotRecord(Base):
    __tablename__ = "response_diagnostic_snapshots"
    __table_args__ = (
        Index("ix_response_diag_scope_expiry", "guild_id", "channel_id", "expires_at", "captured_at"),
    )

    source_message_id: Mapped[MessageKey]
    guild_id: Mapped[BigInt]
    channel_id: Mapped[BigInt]
    source_user_id: Mapped[BigInt]
    source_message_url: Mapped[str]
    captured_at: Mapped[datetime]
    expires_at: Mapped[datetime] = mapped_column(index=True)
    prompt: Mapped[str]
    context_lines: Mapped[StringList]
    image_context_lines: Mapped[StringList]
    reply_text: Mapped[str]
    metrics: Mapped[dict[str, object]] = mapped_column(default=dict)


class ResponseDiagnosticMessageRecord(Base):
    __tablename__ = "response_diagnostic_messages"

    bot_message_id: Mapped[MessageKey]
    source_message_id: Mapped[IndexedDiscordId] = mapped_column(
        ForeignKey(ResponseDiagnosticSnapshotRecord.source_message_id, ondelete="CASCADE")
    )


class BadBotFeedbackRecord(Base):
    """Durable archive for diagnostics explicitly flagged by a server member."""

    __tablename__ = "bad_bot_feedback"
    __table_args__ = (
        Index("ix_bad_bot_feedback_scope_created", "guild_id", "channel_id", "created_at"),
    )

    feedback_message_id: Mapped[MessageKey]
    source_message_id: Mapped[IndexedDiscordId]
    guild_id: Mapped[BigInt]
    channel_id: Mapped[BigInt]
    source_user_id: Mapped[BigInt]
    feedback_user_id: Mapped[BigInt]
    source_message_url: Mapped[str]
    feedback_message_url: Mapped[str]
    feedback_text: Mapped[str]
    bundle: Mapped[str]
    created_at: Mapped[CreatedAt]


class ChannelAlias(_Row):
    __tablename__ = "channel_aliases"

    guild_id: Mapped[IndexedDiscordId]
    alias: Mapped[IndexedStr64]
    channel_id: Mapped[BigInt]
    created_at: Mapped[CreatedAt]


class MemberAlias(_Row):
    __tablename__ = "member_aliases"

    guild_id: Mapped[IndexedDiscordId]
    user_id: Mapped[IndexedDiscordId]
    alias: Mapped[IndexedStr64]
    note: Mapped[str] = mapped_column(String(180), default="")
    created_by_id: Mapped[BigInt | None]
    created_at: Mapped[CreatedAt]


class MemberIdentity(_Row):
    """Latest Discord names observed for a guild member."""

    __tablename__ = "member_identities"
    __table_args__ = (
        UniqueConstraint("guild_id", "user_id", name="uq_member_identity_guild_user"),
        Index("ix_member_identity_guild_updated", "guild_id", "updated_at"),
        _AUTOINCREMENT,
    )

    guild_id: Mapped[IndexedDiscordId]
    user_id: Mapped[IndexedDiscordId]
    username: Mapped[Str64] = mapped_column(default="")
    global_name: Mapped[Str64] = mapped_column(default="")
    display_name: Mapped[Str64] = mapped_column(default="")
    updated_at: Mapped[UpdatedAt]


class LiveBenchmarkAttemptRecord(_Row):
    """One isolated attempt from an explicitly requested live-model benchmark."""

    __tablename__ = "live_benchmark_attempts"
    __table_args__ = (
        UniqueConstraint("batch_id", "case_id", "attempt_index", name="uq_live_benchmark_batch_case_attempt"),
        Index("ix_live_benchmark_case_status_created", "case_id", "status", "created_at"),
        Index("ix_live_benchmark_status_created", "status", "created_at"),
        _AUTOINCREMENT,
    )

    batch_id: Mapped[IndexedStr64]
    suite_version: Mapped[Str32]
    case_id: Mapped[str] = mapped_column(String(96))
    attempt_index: Mapped[int]
    mode: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16))
    score: Mapped[float] = mapped_column(default=0.0)
    max_score: Mapped[float] = mapped_column(default=0.0)
    failed_checks: Mapped[StringList]
    agent_run_id: Mapped[IndexedStr64 | None]
    model: Mapped[Str255 | None]
    provider: Mapped[Str64 | None]
    profile: Mapped[Str32 | None]
    prompt_tokens: Mapped[Counter]
    completion_tokens: Mapped[Counter]
    total_tokens: Mapped[Counter]
    latency_ms: Mapped[Counter]
    tools_called: Mapped[StringList]
    error: Mapped[str | None]
    failure_artifact_json: Mapped[str | None]
    created_at: Mapped[CreatedAt]
    expires_at: Mapped[datetime] = mapped_column(index=True)
