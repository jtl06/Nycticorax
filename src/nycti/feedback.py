"""Bad-bot feedback handling: in-memory snapshot cache, scoped lookup, bundle formatting and delivery.

Persistence (snapshots, archives, telemetry reads, TTL and redaction) lives in `nycti.feedback_store`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import re
from typing import TYPE_CHECKING, Any

from nycti.diagnostics import format_table, redact_diagnostic_secrets, step_model, text_block
from nycti.discord.channel_access import is_public_channel
from nycti.discord.rate_limits import DISCORD_OUTBOUND_CIRCUIT_BREAKER
from nycti.feedback_store import (
    FEEDBACK_MAX_AGE,
    LATEST_FEEDBACK_MAX_AGE,
    FeedbackEvent,
    ResponseDiagnosticSnapshot,
    archive_feedback,
    feedback_is_archived,
    load_persisted_response_diagnostic_snapshot,
    load_run_telemetry,
    persist_response_diagnostic_snapshot,
)

if TYPE_CHECKING:
    from nycti.db.session import Database
    from nycti.agent import AgentRequest
    from nycti.chat.contracts import AgentReply

BAD_BOT_RE = re.compile(r"^\s*bad\s+bot\s*(?::|$)", re.IGNORECASE)
FEEDBACK_CACHE_LIMIT = 24
FEEDBACK_BUNDLE_CHAR_LIMIT = 240_000
LOGGER = logging.getLogger(__name__)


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


class ResponseDiagnostics:
    """One scoped cache and archive policy. Synthetic conversations have no database."""

    def __init__(
        self, database: Database | None = None, *, persist_snapshots: bool = False, debug_channel_id: int | None = None,
        max_entries: int = FEEDBACK_CACHE_LIMIT, max_age: timedelta = FEEDBACK_MAX_AGE,
    ) -> None:
        self.database = database
        self.persist_snapshots = persist_snapshots
        self.debug_channel_id = debug_channel_id
        self.max_entries = max(max_entries, 1)
        self.max_age = max_age
        self._snapshots: list[ResponseDiagnosticSnapshot] = []

    async def capture(
        self, request: AgentRequest, reply: AgentReply, *,
        source_url: str, delivered_ids: list[int],
    ) -> None:
        """Only complete replies are addressable. A partial delivery still contributes timing."""
        from nycti.usage import record_message_debug_stats

        database = self.database
        if reply.metrics is None or database is None:
            return
        ids = request.message_ids()
        if delivered_ids:
            snapshot = ResponseDiagnosticSnapshot(
                captured_at=datetime.now(timezone.utc), guild_id=ids["guild_id"], channel_id=ids["channel_id"],
                source_message_id=ids["source_message_id"], source_message_url=source_url, source_user_id=request.user_id,
                prompt=request.prompt, context_lines=tuple(request.context_lines),
                image_context_lines=tuple(request.image_context_lines), reply_text=reply.text, metrics=dict(reply.metrics),
            )
            await self.remember(snapshot, delivered_ids)
        try:
            async with database.session() as session:
                await record_message_debug_stats(session, metrics=reply.metrics, **ids)
                await session.commit()
        except Exception:
            LOGGER.warning("Failed to record message debug timing stats.", exc_info=True)

    async def remember(self, snapshot: ResponseDiagnosticSnapshot, delivered_ids: list[int]) -> None:
        self.record(snapshot, bot_message_ids=delivered_ids)
        if self.database is not None:
            await persist_response_diagnostic_snapshot(self.database, snapshot=snapshot, enabled=self.persist_snapshots)

    def record(self, snapshot: ResponseDiagnosticSnapshot, *, bot_message_ids: list[int]) -> None:
        snapshot.bot_message_ids = tuple(dict.fromkeys(bot_message_ids))
        self._snapshots.append(snapshot)
        self.prune(now=snapshot.captured_at)

    def find(
        self, *, channel_id: int, reference_message_id: int | None, now: datetime, source_user_id: int | None = None,
    ) -> ResponseDiagnosticSnapshot | None:
        self.prune(now=now)
        for snapshot in reversed(self._snapshots):
            if snapshot.channel_id != channel_id:
                continue
            if reference_message_id is not None:
                if reference_message_id in snapshot.bot_message_ids:
                    return snapshot
            elif (snapshot.captured_at > now - LATEST_FEEDBACK_MAX_AGE
                  and (source_user_id is None or snapshot.source_user_id == source_user_id)):
                return snapshot
        return None

    def prune(self, *, now: datetime) -> None:
        cutoff = now - self.max_age
        self._snapshots = [s for s in self._snapshots[-self.max_entries:] if s.captured_at > cutoff]

    async def lookup(
        self, *, guild_id: int, channel_id: int, reference_message_id: int | None,
        source_user_id: int | None = None,
    ) -> ResponseDiagnosticSnapshot | None:
        now = datetime.now(timezone.utc)
        snapshot = self.find(channel_id=channel_id, reference_message_id=reference_message_id,
                              now=now, source_user_id=source_user_id)
        if snapshot is not None:
            return snapshot if snapshot.guild_id == guild_id else None
        if self.database is None:
            return None
        return await load_persisted_response_diagnostic_snapshot(
            self.database, guild_id=guild_id, channel_id=channel_id, reference_message_id=reference_message_id,
            now=now, enabled=self.persist_snapshots, source_user_id=source_user_id,
        )

    async def report(
        self, bot, *, guild_id: int, channel_id: int, event: FeedbackEvent,
        reference_message_id: int | None = None, allow_latest: bool = False,
    ) -> ResponseFeedbackResult:
        """Only an explicit self-report may omit the target; then restrict it to the caller."""
        database = self.database
        if database is None or (reference_message_id is None and not allow_latest):
            return ResponseFeedbackResult(found=False)
        snapshot = await self.lookup(
            guild_id=guild_id, channel_id=channel_id, reference_message_id=reference_message_id,
            source_user_id=event.feedback_user_id if allow_latest else None,
        )
        if snapshot is None:
            return ResponseFeedbackResult(found=False)
        source_id = snapshot.source_message_id
        if await feedback_is_archived(database, snapshot=snapshot):
            LOGGER.info("Response feedback source_message_id=%s was already archived; skipping duplicate report.",
                        source_id)
            return ResponseFeedbackResult(found=True, archived=True, duplicate=True,
                                          source_message_id=source_id, snapshot=snapshot)

        bundle = await build_bad_bot_feedback_bundle(database, snapshot=snapshot, event=event)
        archived = await archive_feedback(database, snapshot=snapshot, event=event, bundle=bundle)
        sent = await send_bad_bot_feedback(
            bot, debug_channel_id=self.debug_channel_id, snapshot=snapshot, event=event, bundle=bundle,
        )
        LOGGER.info("Response feedback source_message_id=%s feedback_message_id=%s archived=%s debug_sent=%s.",
                    source_id, event.feedback_message_id, archived, sent)
        if archived or sent:
            await _demote_procedures(bot, snapshot)
            if event.feedback_user_id == snapshot.source_user_id and snapshot.metrics.get("personal_skill_ids"):
                from nycti.procedures.skills import demote_skills

                try:
                    await demote_skills(database, guild_id, event.feedback_user_id, snapshot.metrics["personal_skill_ids"])
                except Exception:
                    LOGGER.warning("Failed to pause personal methods after feedback.", exc_info=True)
        return ResponseFeedbackResult(found=True, archived=archived, sent=sent,
                                      source_message_id=source_id, snapshot=snapshot)


def is_bad_bot_feedback(text: str) -> bool:
    return bool(BAD_BOT_RE.search(text))


def feedback_has_correction_detail(text: str) -> bool:
    match = BAD_BOT_RE.search(text)
    return match is not None and bool(text[match.end() :].strip(" \t\r\n:;,.!-"))


async def report_message(bot, guild_id, channel_id, message_id, user_id, event_id, text):
    url = f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"
    return await bot.diagnostics.report(
        bot, guild_id=guild_id, channel_id=channel_id, reference_message_id=message_id,
        event=FeedbackEvent(event_id, url, user_id, text),
    )


async def handle_bad_bot_feedback(bot, feedback_message) -> bool:
    """Archive and forward a direct-reply feedback report without an LLM call."""
    reference = getattr(getattr(feedback_message, "reference", None), "message_id", None)
    if reference is None:
        return False
    result = await bot.diagnostics.report(
        bot, guild_id=feedback_message.guild.id, channel_id=feedback_message.channel.id, reference_message_id=reference,
        event=FeedbackEvent(feedback_message.id, feedback_message.jump_url, feedback_message.author.id, feedback_message.content),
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
            and feedback_message.author.id == snapshot.source_user_id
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
            public_source=is_public_channel(feedback_message.channel, getattr(feedback_message.guild, "default_role", None)),
        )
    return True


async def send_bad_bot_feedback(
    bot,
    *,
    debug_channel_id: int | None,
    snapshot: ResponseDiagnosticSnapshot,
    event: FeedbackEvent,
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
            f"feedback_message_id: {event.feedback_message_id}",
            f"source_message_url: {snapshot.source_message_url}",
            f"agent_run_id: {snapshot.metrics.get('agent_run_id', '')}",
            "attachment: redacted response replay bundle",
        ),
        attachment_text=bundle,
        attachment_filename=f"nycti-bad-bot-{snapshot.source_message_id}.txt",
    )


async def build_bad_bot_feedback_bundle(
    database, *, snapshot: ResponseDiagnosticSnapshot, event: FeedbackEvent,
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
        f"feedback_message_id: {event.feedback_message_id}",
        f"feedback_message_url: {event.feedback_message_url}",
        f"feedback_user_id: {event.feedback_user_id}",
        f"feedback: {event.feedback_text}",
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

    telemetry = await load_run_telemetry(database, run_id=run_id)
    if telemetry is None:
        return ["(failed to load correlated telemetry)"]
    run = telemetry.run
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
            for row in telemetry.steps
        ),
    )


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
    await DISCORD_OUTBOUND_CIRCUIT_BREAKER.request(lambda: feedback_message.reply(content, mention_author=False))
