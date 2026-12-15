"""Response snapshots and bad-bot feedback: scoped lookup, redaction, expiry and archival."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, TypeVar

from sqlalchemy import delete, select

from nycti.db.models import AgentRunEvent, AgentStepEvent, BadBotFeedbackRecord
from nycti.db.models import ResponseDiagnosticMessageRecord as Message
from nycti.db.models import ResponseDiagnosticSnapshotRecord as Snapshot
from nycti.diagnostics import format_table, redact_diagnostic_secrets, step_model, text_block
from nycti.discord.rate_limits import DISCORD_OUTBOUND_CIRCUIT_BREAKER

if TYPE_CHECKING:
    from nycti.db.session import Database
BAD_BOT_RE = re.compile(r"^\s*bad\s+bot\b", re.IGNORECASE)
FEEDBACK_MAX_AGE = timedelta(hours=24)
LATEST_FEEDBACK_MAX_AGE = timedelta(minutes=15)
FEEDBACK_CACHE_LIMIT = 24
FEEDBACK_BUNDLE_CHAR_LIMIT = 240_000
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
class ResponseFeedbackResult:
    found: bool
    archived: bool = False
    sent: bool = False
    duplicate: bool = False
    source_message_id: int | None = None
    snapshot: ResponseDiagnosticSnapshot | None = None

    @property
    def logged(self) -> bool:
        return self.archived or self.sent


class ResponseDiagnosticCache:
    def __init__(
        self,
        *,
        max_entries: int = FEEDBACK_CACHE_LIMIT,
        max_age: timedelta = FEEDBACK_MAX_AGE,
    ) -> None:
        self.max_entries = max(max_entries, 1)
        self.max_age = max_age
        self._snapshots: list[ResponseDiagnosticSnapshot] = []
        self._by_message_id: dict[int, ResponseDiagnosticSnapshot] = {}

    def record(self, snapshot: ResponseDiagnosticSnapshot, *, bot_message_ids: list[int]) -> None:
        snapshot.bot_message_ids = tuple(dict.fromkeys(bot_message_ids))
        self._snapshots.append(snapshot)
        self.prune(now=snapshot.captured_at)

    def find(
        self,
        *,
        channel_id: int,
        reference_message_id: int | None,
        now: datetime,
        source_user_id: int | None = None,
    ) -> ResponseDiagnosticSnapshot | None:
        self.prune(now=now)
        if reference_message_id is not None:
            snapshot = self._by_message_id.get(reference_message_id)
            return snapshot if snapshot is not None and snapshot.channel_id == channel_id else None
        return next(
            (
                snapshot
                for snapshot in reversed(self._snapshots)
                if snapshot.channel_id == channel_id
                and snapshot.captured_at > now - LATEST_FEEDBACK_MAX_AGE
                and (source_user_id is None or snapshot.source_user_id == source_user_id)
            ),
            None,
        )

    def prune(self, *, now: datetime) -> None:
        cutoff = now - self.max_age
        self._snapshots = [s for s in self._snapshots[-self.max_entries :] if s.captured_at > cutoff]
        self._by_message_id = {
            message_id: snapshot for snapshot in self._snapshots for message_id in snapshot.bot_message_ids
        }


def is_bad_bot_feedback(text: str) -> bool:
    return bool(BAD_BOT_RE.search(text))


def feedback_has_correction_detail(text: str) -> bool:
    match = BAD_BOT_RE.search(text)
    return match is not None and len(text[match.end() :].strip(" \t\r\n:;,.!-")) >= 3


async def find_response_snapshot(
    *, database: Database, cache: ResponseDiagnosticCache, guild_id: int, channel_id: int,
    reference_message_id: int | None, persist_snapshots: bool, source_user_id: int | None = None,
) -> ResponseDiagnosticSnapshot | None:
    """Resolve a snapshot from memory, then the opt-in store, never across guild or channel scope."""
    now = datetime.now(timezone.utc)
    snapshot = cache.find(channel_id=channel_id, reference_message_id=reference_message_id,
                          now=now, source_user_id=source_user_id)
    if snapshot is not None:
        return snapshot if snapshot.guild_id == guild_id else None
    return await load_persisted_response_diagnostic_snapshot(
        database, guild_id=guild_id, channel_id=channel_id, reference_message_id=reference_message_id,
        now=now, enabled=persist_snapshots, source_user_id=source_user_id,
    )


async def record_response_feedback(
    bot,
    *,
    database: Database,
    debug_channel_id: int | None,
    persist_snapshots: bool,
    cache: ResponseDiagnosticCache,
    guild_id: int,
    channel_id: int,
    feedback_message_id: int,
    feedback_message_url: str,
    feedback_user_id: int,
    feedback_text: str,
    reference_message_id: int | None = None,
    allow_latest: bool = False,
) -> ResponseFeedbackResult:
    """Archive and forward feedback for a referenced or recent Nycti response."""
    if reference_message_id is None and not allow_latest:
        return ResponseFeedbackResult(found=False)
    snapshot = await find_response_snapshot(
        database=database, cache=cache, guild_id=guild_id, persist_snapshots=persist_snapshots,
        channel_id=channel_id, reference_message_id=reference_message_id,
        source_user_id=feedback_user_id if allow_latest else None,
    )
    if snapshot is None:
        return ResponseFeedbackResult(found=False)
    source_id = snapshot.source_message_id
    if await _response_feedback_is_archived(database, snapshot=snapshot):
        LOGGER.info("Response feedback source_message_id=%s was already archived; skipping duplicate report.",
                    source_id)
        return ResponseFeedbackResult(found=True, archived=True, duplicate=True,
                                      source_message_id=source_id, snapshot=snapshot)

    feedback_message = SimpleNamespace(
        id=feedback_message_id, jump_url=feedback_message_url,
        author=SimpleNamespace(id=feedback_user_id), content=feedback_text,
    )
    bundle = await build_bad_bot_feedback_bundle(
        database, snapshot=snapshot, feedback_message_id=feedback_message_id,
        feedback_message_url=feedback_message_url, feedback_user_id=feedback_user_id,
        feedback_text=feedback_text,
    )
    archived = await archive_bad_bot_feedback(
        database, snapshot=snapshot, feedback_message=feedback_message, bundle=bundle
    )
    sent = await send_bad_bot_feedback(
        bot, debug_channel_id=debug_channel_id, snapshot=snapshot,
        feedback_message=feedback_message, bundle=bundle,
    )
    LOGGER.info("Response feedback source_message_id=%s feedback_message_id=%s archived=%s debug_sent=%s.",
                source_id, feedback_message_id, archived, sent)
    if archived or sent:
        await _demote_procedures(bot, snapshot)
    return ResponseFeedbackResult(found=True, archived=archived, sent=sent,
                                  source_message_id=source_id, snapshot=snapshot)


async def handle_bad_bot_feedback(
    bot,
    *,
    database: Database,
    debug_channel_id: int | None,
    persist_snapshots: bool,
    cache: ResponseDiagnosticCache,
    feedback_message,
) -> bool:
    """Archive and forward a direct-reply feedback report without an LLM call."""
    reference_message_id = getattr(getattr(feedback_message, "reference", None), "message_id", None)
    if reference_message_id is None:
        return False
    result = await record_response_feedback(
        bot, database=database, debug_channel_id=debug_channel_id, persist_snapshots=persist_snapshots,
        cache=cache, guild_id=feedback_message.guild.id, channel_id=feedback_message.channel.id,
        feedback_message_id=feedback_message.id, feedback_message_url=feedback_message.jump_url,
        feedback_user_id=feedback_message.author.id, feedback_text=feedback_message.content,
        reference_message_id=reference_message_id,
    )
    if not result.found:
        reply = "I couldn't find that reply. Reply directly to a Nycti message from the last 24 hours."
    elif result.duplicate:
        reply = "That response is already logged for review."
    elif result.sent:
        reply = "Logged that response for review."
    elif result.archived:
        reply = "Saved those diagnostics for review, but couldn't send them to the debug channel."
    else:
        reply = "I found that response, but couldn't send its diagnostics to the debug channel."
    await _send_feedback_reply(feedback_message, reply)

    snapshot = result.snapshot
    schedule_memory = getattr(getattr(bot, "_background_memory_writer", None), "schedule", None)
    if (result.found and result.logged and snapshot is not None and callable(schedule_memory)
            and feedback_has_correction_detail(feedback_message.content)):
        schedule_memory(
            guild_id=feedback_message.guild.id,
            channel_id=feedback_message.channel.id,
            user_id=feedback_message.author.id,
            source_message_id=feedback_message.id,
            current_message=feedback_message.content,
            recent_context="\n".join([
                *snapshot.context_lines,
                f"Original request: {snapshot.prompt}",
                f"Nycti replied: {snapshot.reply_text}",
            ]),
            correction_context=True,
        )
    return True


async def send_bad_bot_feedback(
    bot,
    *,
    debug_channel_id: int | None,
    snapshot: ResponseDiagnosticSnapshot,
    feedback_message,
    bundle: str,
) -> bool:
    from nycti.error_debug import send_error_debug_message

    if debug_channel_id is None:
        return False
    return await send_error_debug_message(
        bot,
        channel_id=debug_channel_id,
        content=text_block(
            "nycti_response_feedback",
            "rating: bad",
            f"source_message_id: {snapshot.source_message_id}",
            f"feedback_message_id: {feedback_message.id}",
            f"source_message_url: {snapshot.source_message_url}",
            f"agent_run_id: {snapshot.metrics.get('agent_run_id', '')}",
            "attachment: redacted response replay bundle",
        ),
        attachment_text=bundle,
        attachment_filename=f"nycti-bad-bot-{snapshot.source_message_id}.txt",
    )


async def archive_bad_bot_feedback(
    database: Database,
    *,
    snapshot: ResponseDiagnosticSnapshot,
    feedback_message,
    bundle: str,
) -> bool:
    """Keep submitted or self-reported feedback after its source snapshot expires."""

    async def archive(session) -> bool:
        existing = await session.scalar(_archived_feedback_query(snapshot))
        if existing is None or existing == feedback_message.id:
            await _upsert(session, BadBotFeedbackRecord, feedback_message.id, {
                "feedback_message_id": feedback_message.id,
                **_redact_fields({
                    "source_message_id": snapshot.source_message_id,
                    "guild_id": snapshot.guild_id,
                    "channel_id": snapshot.channel_id,
                    "source_user_id": snapshot.source_user_id,
                    "feedback_user_id": feedback_message.author.id,
                    "source_message_url": snapshot.source_message_url,
                    "feedback_message_url": feedback_message.jump_url,
                    "feedback_text": feedback_message.content,
                    "bundle": bundle,
                }),
            })
            await session.commit()
        return True

    return await _in_session(database, archive, default=False, failure="Failed to archive bad-bot feedback.")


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
                      {"source_message_id": source_id, **_redacted_snapshot_payload(snapshot)})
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


async def prune_expired_response_diagnostics(session, *, now: datetime) -> int:
    expired_source_ids = select(Snapshot.source_message_id).where(Snapshot.expires_at <= now)
    await session.execute(delete(Message).where(Message.source_message_id.in_(expired_source_ids)))
    result = await session.execute(delete(Snapshot).where(Snapshot.expires_at <= now))
    return int(getattr(result, "rowcount", 0) or 0)


async def build_bad_bot_feedback_bundle(
    database,
    *,
    snapshot: ResponseDiagnosticSnapshot,
    feedback_message_id: int,
    feedback_message_url: str,
    feedback_user_id: int,
    feedback_text: str,
) -> str:
    metrics = snapshot.metrics
    public_metrics = {
        key: value for key, value in metrics.items()
        if not key.startswith("_") and not key.endswith("_request_json")
    }
    sections = [
        "nycti_bad_bot_feedback_bundle",
        f"captured_at: {datetime.now(timezone.utc).isoformat()}",
        f"guild_id: {snapshot.guild_id}",
        f"channel_id: {snapshot.channel_id}",
        f"source_message_id: {snapshot.source_message_id}",
        f"source_message_url: {snapshot.source_message_url}",
        f"source_user_id: {snapshot.source_user_id}",
        f"bot_message_ids: {', '.join(str(value) for value in snapshot.bot_message_ids)}",
        f"feedback_message_id: {feedback_message_id}",
        f"feedback_message_url: {feedback_message_url}",
        f"feedback_user_id: {feedback_user_id}",
        f"feedback: {feedback_text}",
        "",
        "original_request",
        snapshot.prompt,
        "",
        "bounded_discord_context",
        *(snapshot.context_lines or ("(none)",)),
        "",
        "image_context",
        *(snapshot.image_context_lines or ("(none)",)),
        "",
        "nycti_reply",
        snapshot.reply_text,
        "",
        "run_metrics",
        json.dumps(public_metrics, ensure_ascii=True, indent=2, sort_keys=True),
        "",
        "agent_messages_and_tool_results",
        str(metrics.get("_diagnostic_agent_messages_json", "(unavailable)")),
        "",
        "exposed_tool_schemas",
        str(metrics.get("_diagnostic_tool_schemas_json", "(unavailable)")),
        "",
        "Recorded tool outcomes (curate before using as benchmark fixtures):",
        str(metrics.get("_diagnostic_tool_fixtures_json", "(unavailable)")),
        "",
        "persisted_run_telemetry",
        *await _load_run_telemetry(database, run_id=str(metrics.get("agent_run_id", "") or "")),
        "",
        "notes",
        "- The bounded snapshot was captured when Nycti sent the response; this bundle was emitted after explicit user feedback or a Nycti self-report.",
        "- Context is bounded to the original request payload; obvious credentials and embedded images are redacted.",
    ]
    bundle = redact_diagnostic_secrets("\n".join(sections))
    if len(bundle) > FEEDBACK_BUNDLE_CHAR_LIMIT:
        bundle = bundle[: FEEDBACK_BUNDLE_CHAR_LIMIT - 16].rstrip() + "\n[truncated]"
    return bundle


async def _load_run_telemetry(database, *, run_id: str) -> list[str]:
    if not run_id or not hasattr(database, "session"):
        return ["(unavailable)"]

    async def load(session) -> list[str]:
        run = await session.scalar(select(AgentRunEvent).where(AgentRunEvent.run_id == run_id))
        steps = (await session.scalars(
            select(AgentStepEvent).where(AgentStepEvent.run_id == run_id).order_by(AgentStepEvent.step_index)
        )).all()
        summary = [] if run is None else [
            f"run status={run.final_status} stop={run.stop_reason or ''} failure={run.failure_reason or ''} "
            f"turns={run.model_turn_count} tools={run.tool_call_count} ms={run.latency_ms}"
        ]
        return summary + format_table(
            "idx | state | feature | provider | model | tool | status | stop | ms | tokens | details",
            (
                [row.step_index, row.state, row.feature or "", row.provider or "", step_model(row),
                 row.tool_name or "", row.status or "", row.stop_reason or "", row.latency_ms,
                 row.total_tokens, json.dumps(row.details, ensure_ascii=True, sort_keys=True)]
                for row in steps
            ),
        )

    return await _in_session(database, load, default=["(failed to load correlated telemetry)"],
                             failure="Failed to load correlated run telemetry for feedback.")


async def _response_feedback_is_archived(database: Database, *, snapshot: ResponseDiagnosticSnapshot) -> bool:
    async def check(session) -> bool:
        return await session.scalar(_archived_feedback_query(snapshot)) is not None

    return await _in_session(database, check, default=False,
                             failure="Failed to check for duplicate bad-bot feedback.")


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


async def _demote_procedures(bot: Any, snapshot: ResponseDiagnosticSnapshot) -> None:
    demote = getattr(bot, "_demote_response_procedures", None)
    if not callable(demote):
        return
    try:
        demoted = await demote(snapshot.metrics)
    except Exception:
        LOGGER.warning("Failed to demote procedure memory after response feedback.", exc_info=True)
        return
    if demoted:
        LOGGER.info("Demoted %s procedure memory row(s) after feedback for source message %s.",
                    demoted, snapshot.source_message_id)


async def _send_feedback_reply(feedback_message, content: str) -> None:
    if DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
        return
    try:
        await feedback_message.reply(content, mention_author=False)
    except Exception as exc:
        if not DISCORD_OUTBOUND_CIRCUIT_BREAKER.record_exception(exc):
            raise


def _redacted_snapshot_payload(snapshot: ResponseDiagnosticSnapshot) -> dict[str, object]:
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
