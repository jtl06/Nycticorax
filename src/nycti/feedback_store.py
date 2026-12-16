"""Storage boundary for response snapshots, feedback archives and correlated run telemetry.

Every database read or write for feedback goes through this module. Persisted values are
redacted here, expiry is enforced here, and every action is best-effort so diagnostics can
never break replies.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
from typing import TYPE_CHECKING, Any, TypeVar

from sqlalchemy import delete, select, tuple_

from nycti.db.models import AgentRunEvent, AgentStepEvent, BadBotFeedbackRecord
from nycti.db.models import ResponseDiagnosticMessageRecord as Message
from nycti.db.models import ResponseDiagnosticSnapshotRecord as Snapshot
from nycti.diagnostics import redact_diagnostic_secrets

if TYPE_CHECKING:
    from nycti.db.session import Database
FEEDBACK_MAX_AGE = timedelta(hours=24)
LATEST_FEEDBACK_MAX_AGE = timedelta(minutes=15)
LOGGER = logging.getLogger(__name__)
T = TypeVar("T")


@dataclass(slots=True)
class ResponseDiagnosticSnapshot:
    captured_at: datetime
    guild_id: int
    channel_id: int
    source_message_id: int
    source_message_url: str
    source_user_id: int
    prompt: str
    context_lines: tuple[str, ...]
    image_context_lines: tuple[str, ...]
    reply_text: str
    metrics: dict[str, int | str]
    bot_message_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class FeedbackArchiveEntry:
    feedback_message_id: int
    feedback_message_url: str
    feedback_user_id: int
    feedback_text: str
    bundle: str


@dataclass(frozen=True, slots=True)
class RunSummaryRecord:
    final_status: str
    stop_reason: str | None
    failure_reason: str | None
    model_turn_count: int
    tool_call_count: int
    latency_ms: int


@dataclass(frozen=True, slots=True)
class RunStepRecord:
    step_index: int
    state: str
    feature: str | None
    provider: str | None
    requested_model: str | None
    active_model: str | None
    tool_name: str | None
    status: str | None
    stop_reason: str | None
    latency_ms: int
    total_tokens: int
    details: dict[str, object]


@dataclass(frozen=True, slots=True)
class RunTelemetryRecord:
    run: RunSummaryRecord | None
    steps: tuple[RunStepRecord, ...]


async def persist_response_diagnostic_snapshot(
    database: Database,
    *,
    snapshot: ResponseDiagnosticSnapshot,
    enabled: bool = False,
) -> bool:
    """Persist an explicitly enabled, redacted snapshot with a fixed expiry."""
    if not enabled:
        return False

    async def persist(session) -> bool:
        source_id = snapshot.source_message_id
        await prune_expired_response_diagnostics(session, now=snapshot.captured_at)
        await session.execute(delete(Message).where(Message.source_message_id == source_id))
        await _upsert(session, Snapshot, source_id,
                      {"source_message_id": source_id, **redacted_snapshot_payload(snapshot)})
        await session.flush()
        session.add_all(
            Message(bot_message_id=message_id, source_message_id=source_id)
            for message_id in dict.fromkeys(snapshot.bot_message_ids)
        )
        await session.commit()
        return True

    return await _in_session(database, persist, default=False,
                             failure="Failed to persist short-lived bad-bot diagnostics.")


async def load_persisted_response_diagnostic_snapshot(
    database: Database,
    *,
    guild_id: int,
    channel_id: int,
    reference_message_id: int | None,
    now: datetime,
    enabled: bool = False,
    source_user_id: int | None = None,
) -> ResponseDiagnosticSnapshot | None:
    if not enabled:
        return None

    async def load(session) -> ResponseDiagnosticSnapshot | None:
        deleted_count = await prune_expired_response_diagnostics(session, now=now)
        # Scope filters precede LIMIT so newer rows elsewhere can never shadow a match.
        statement = select(Snapshot).where(
            Snapshot.guild_id == guild_id, Snapshot.channel_id == channel_id, Snapshot.expires_at > now,
        )
        if reference_message_id is not None:
            statement = statement.join(
                Message, Message.source_message_id == Snapshot.source_message_id
            ).where(Message.bot_message_id == reference_message_id)
        else:
            statement = statement.where(Snapshot.captured_at > now - LATEST_FEEDBACK_MAX_AGE)
            if source_user_id is not None:
                statement = statement.where(Snapshot.source_user_id == source_user_id)
            statement = statement.order_by(Snapshot.captured_at.desc())
        row = await session.scalar(statement.limit(1))
        snapshot: ResponseDiagnosticSnapshot | None = None
        if row is not None:
            bot_message_ids = tuple(await session.scalars(
                select(Message.bot_message_id)
                .where(Message.source_message_id == row.source_message_id)
                .order_by(Message.bot_message_id)
            ))
            snapshot = _snapshot_from_record(row, bot_message_ids=bot_message_ids)
        if deleted_count > 0:
            await session.commit()
        return snapshot

    return await _in_session(database, load, default=None, failure="Failed to load persisted bad-bot diagnostics.")


async def load_report_receipts(
    database: Database, *, scopes: dict[int, tuple[int, int]], now: datetime, enabled: bool,
) -> dict[int, str]:
    """Load only public report JSON for visible message IDs and their exact guild/channel pairs."""
    from nycti.market_receipts import RECEIPTS_KEY

    if not enabled or not scopes:
        return {}

    async def load(session) -> dict[int, str]:
        rows = await session.execute(
            select(Message.bot_message_id, Snapshot.metrics[RECEIPTS_KEY].as_string())
            .join(Snapshot, Snapshot.source_message_id == Message.source_message_id)
            .where(
                Snapshot.expires_at > now,
                tuple_(Message.bot_message_id, Snapshot.guild_id, Snapshot.channel_id).in_(
                    [(mid, guild, channel) for mid, (guild, channel) in scopes.items()]
                ),
            )
        )
        return {mid: value for mid, value in rows if isinstance(value, str)}

    return await _in_session(database, load, default={}, failure="Could not load public market receipts.")


async def prune_expired_response_diagnostics(session, *, now: datetime) -> int:
    """Delete expired snapshots in the caller's session; the caller owns the commit."""
    expired_source_ids = select(Snapshot.source_message_id).where(Snapshot.expires_at <= now)
    await session.execute(delete(Message).where(Message.source_message_id.in_(expired_source_ids)))
    result = await session.execute(delete(Snapshot).where(Snapshot.expires_at <= now))
    return int(getattr(result, "rowcount", 0) or 0)


async def archive_feedback(
    database: Database,
    *,
    snapshot: ResponseDiagnosticSnapshot,
    entry: FeedbackArchiveEntry,
) -> bool:
    """Keep redacted feedback after its source snapshot expires, once per reviewed response."""

    async def archive(session) -> bool:
        existing = await session.scalar(_archived_feedback_query(snapshot))
        if existing is None or existing == entry.feedback_message_id:
            await _upsert(session, BadBotFeedbackRecord, entry.feedback_message_id, {
                "feedback_message_id": entry.feedback_message_id,
                **_redact_fields({
                    "source_message_id": snapshot.source_message_id,
                    "guild_id": snapshot.guild_id,
                    "channel_id": snapshot.channel_id,
                    "source_user_id": snapshot.source_user_id,
                    "feedback_user_id": entry.feedback_user_id,
                    "source_message_url": snapshot.source_message_url,
                    "feedback_message_url": entry.feedback_message_url,
                    "feedback_text": entry.feedback_text,
                    "bundle": entry.bundle,
                }),
            })
            await session.commit()
        return True

    return await _in_session(database, archive, default=False, failure="Failed to archive bad-bot feedback.")


async def feedback_is_archived(database: Database, *, snapshot: ResponseDiagnosticSnapshot) -> bool:
    async def check(session) -> bool:
        return await session.scalar(_archived_feedback_query(snapshot)) is not None

    return await _in_session(database, check, default=False,
                             failure="Failed to check for duplicate bad-bot feedback.")


async def load_run_telemetry(database: Any, *, run_id: str) -> RunTelemetryRecord | None:
    """Return correlated run/step telemetry, or None when loading fails."""

    async def load(session) -> RunTelemetryRecord:
        run = await session.scalar(select(AgentRunEvent).where(AgentRunEvent.run_id == run_id))
        steps = (await session.scalars(
            select(AgentStepEvent).where(AgentStepEvent.run_id == run_id).order_by(AgentStepEvent.step_index)
        )).all()
        return RunTelemetryRecord(
            run=None if run is None else RunSummaryRecord(
                final_status=run.final_status, stop_reason=run.stop_reason, failure_reason=run.failure_reason,
                model_turn_count=run.model_turn_count, tool_call_count=run.tool_call_count,
                latency_ms=run.latency_ms,
            ),
            steps=tuple(
                RunStepRecord(
                    step_index=row.step_index, state=row.state, feature=row.feature, provider=row.provider,
                    requested_model=row.requested_model, active_model=row.active_model,
                    tool_name=row.tool_name, status=row.status, stop_reason=row.stop_reason,
                    latency_ms=row.latency_ms, total_tokens=row.total_tokens, details=row.details,
                )
                for row in steps
            ),
        )

    return await _in_session(database, load, default=None,
                             failure="Failed to load correlated run telemetry for feedback.")


def _archived_feedback_query(snapshot: ResponseDiagnosticSnapshot) -> Any:
    return select(BadBotFeedbackRecord.feedback_message_id).where(
        BadBotFeedbackRecord.guild_id == snapshot.guild_id,
        BadBotFeedbackRecord.channel_id == snapshot.channel_id,
        BadBotFeedbackRecord.source_message_id == snapshot.source_message_id,
    ).limit(1)


async def _in_session(
    database: Any, action: Callable[[Any], Awaitable[T]], *, default: T, failure: str
) -> T:
    """Run a best-effort diagnostic DB action; diagnostics must never break replies."""
    if not hasattr(database, "session"):
        return default
    try:
        async with database.session() as session:
            return await action(session)
    except Exception:
        LOGGER.warning(failure, exc_info=True)
        return default


async def _upsert(session: Any, model: Any, key: int, values: dict[str, object]) -> None:
    row = await session.get(model, key)
    if row is None:
        session.add(model(**values))
        return
    for name, value in values.items():
        setattr(row, name, value)


def redacted_snapshot_payload(snapshot: ResponseDiagnosticSnapshot) -> dict[str, object]:
    """Single redaction boundary for persisted snapshots, including legacy AppState migration."""
    captured_at = _as_utc(snapshot.captured_at)
    return {
        "captured_at": captured_at,
        "expires_at": captured_at + FEEDBACK_MAX_AGE,
        **_redact_fields({
            "guild_id": snapshot.guild_id,
            "channel_id": snapshot.channel_id,
            "source_user_id": snapshot.source_user_id,
            "source_message_url": snapshot.source_message_url,
            "prompt": snapshot.prompt,
            "context_lines": list(snapshot.context_lines),
            "image_context_lines": list(snapshot.image_context_lines),
            "reply_text": snapshot.reply_text,
            "metrics": dict(snapshot.metrics),
        }),
    }


def _snapshot_from_record(row: Any, *, bot_message_ids: tuple[int, ...]) -> ResponseDiagnosticSnapshot:
    raw_metrics = row.metrics if isinstance(row.metrics, dict) else {}
    return ResponseDiagnosticSnapshot(
        captured_at=_as_utc(row.captured_at),
        guild_id=int(row.guild_id),
        channel_id=int(row.channel_id),
        source_message_id=int(row.source_message_id),
        source_message_url=str(row.source_message_url),
        source_user_id=int(row.source_user_id),
        prompt=str(row.prompt),
        context_lines=tuple(str(item) for item in (row.context_lines or ())),
        image_context_lines=tuple(str(item) for item in (row.image_context_lines or ())),
        reply_text=str(row.reply_text),
        metrics={str(key): item for key, item in raw_metrics.items() if type(item) in {int, str}},
        bot_message_ids=bot_message_ids,
    )


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _redact_fields(values: dict[str, object]) -> dict[str, object]:
    return {key: _redact_snapshot_value(value) for key, value in values.items()}


def _redact_snapshot_value(value: object) -> object:
    if isinstance(value, str):
        return redact_diagnostic_secrets(value)
    if isinstance(value, (list, tuple)):
        return [_redact_snapshot_value(item) for item in value]
    if isinstance(value, dict):
        return _redact_fields({str(key): item for key, item in value.items()})
    return value
