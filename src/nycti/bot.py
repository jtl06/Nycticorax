from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import discord
from discord.ext import commands

from nycti.changelog_service import ChangelogService
from nycti.db.backup_worker import SQLiteBackupWorker
from nycti.chat.run_state import AnswerProfile
from nycti.runtime import build_agent
from nycti.config import Settings
from nycti.db.session import Database
from nycti.debug_summary import DAILY_LOG_SUMMARY_CHECK_SECONDS, post_daily_logs_summary_if_due
from nycti.diagnostics import DiagnosticRequest, send_plsfix_diagnostics
from nycti.discord.common import (
    CONFIGURED_GUILD_ONLY_MESSAGE,
    SERVER_ONLY_MESSAGE,
    is_configured_guild,
)
from nycti.discord.invocation import (
    AmbientAddressednessClassifier,
    DiscordInvocationPolicy,
)
from nycti.discord.message_pipeline import handle_discord_message
from nycti.discord.progress import DiscordResponseProgress
from nycti.discord.reply_controls import LABELS, reply_view, report_message
from nycti.discord.rate_limits import (
    DISCORD_OUTBOUND_CIRCUIT_BREAKER,
    try_discord_request,
)
from nycti.discord.registration import register_bot_commands
from nycti.feedback import (
    ResponseDiagnosticCache,
    handle_bad_bot_feedback,
    prune_expired_response_diagnostics,
)
from nycti.formatting import format_discord_message_link, render_custom_emoji_aliases
from nycti.llm.client import OpenAIClient
from nycti.live_benchmark_storage import prune_expired_live_benchmark_attempts
from nycti.message_context import MessageContextCollector
from nycti.memory.background import BackgroundMemoryWriter
from nycti.memory.maintenance import repair_memory_store
from nycti.emoji_catalog import EmojiCatalog, guild_replacements
from nycti.emoji_learning import EmojiLearner
from nycti.emoji_backfill import EmojiHistoryBackfill
from nycti.procedures import BackgroundProcedureLearner
from nycti.request_control import ActiveRequestRegistry
from nycti.usage import (
    prune_action_idempotency_before,
    prune_agent_telemetry_before,
    prune_message_debug_events_before,
    prune_usage_events_before,
)

LOGGER = logging.getLogger(__name__)
TYPING_HEARTBEAT_SECONDS = 8.0
USAGE_EVENTS_RETENTION_DAYS = 7
DELIVERED_REMINDER_RETENTION_DAYS = 30
MEMORY_RETENTION_NEVER_RETRIEVED_DAYS = 180
MEMORY_RETENTION_STALE_RETRIEVED_DAYS = 365
RETENTION_CHECK_INTERVAL_SECONDS = 86400
_MEMORY_MAINTENANCE_FIELDS = (
    "sensitive_memories_deleted",
    "sensitive_profile_lines_deleted",
    "legacy_memories_normalized",
    "shared_configurations_promoted",
    "shared_watchlist_symbols_migrated",
    "legacy_market_configurations_retired",
)
THUMBS_DOWN = "\U0001f44e"
_EMOJI_MODIFIERS = "️\U0001f3fb\U0001f3fc\U0001f3fd\U0001f3fe\U0001f3ff"


class NyctiCommandTree(discord.app_commands.CommandTree):
    """Single access gate for every slash command, autocomplete and component callback."""

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        if DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
            LOGGER.debug("Ignoring Discord interaction while the outbound rate-limit cooldown is active.")
            return False
        if is_configured_guild(
            guild_id=interaction.guild_id,
            configured_guild_id=self.client.settings.discord_guild_id,
        ):
            return True
        if not interaction.response.is_done():
            if interaction.type is discord.InteractionType.autocomplete:
                request = lambda: interaction.response.autocomplete([])  # noqa: E731
            else:
                notice = SERVER_ONLY_MESSAGE if interaction.guild_id is None else CONFIGURED_GUILD_ONLY_MESSAGE
                request = lambda: interaction.response.send_message(notice, ephemeral=True)  # noqa: E731
            await try_discord_request(request, circuit_breaker=DISCORD_OUTBOUND_CIRCUIT_BREAKER)
        return False

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: discord.app_commands.AppCommandError,
    ) -> None:
        if DISCORD_OUTBOUND_CIRCUIT_BREAKER.record_exception(getattr(error, "original", error)):
            LOGGER.warning(
                "Discord command %r hit HTTP 429; suppressing the command traceback during cooldown.",
                getattr(getattr(interaction, "command", None), "name", None),
            )
            return
        await super().on_error(interaction, error)


class NyctiBot(commands.Bot):
    def __init__(
        self,
        *,
        settings: Settings,
        database: Database,
        llm_client: OpenAIClient,
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = intents.guilds = intents.messages = intents.reactions = True
        super().__init__(command_prefix=commands.when_mentioned, intents=intents, tree_cls=NyctiCommandTree)
        self.settings = settings
        self.started_at_utc = datetime.now(timezone.utc)
        self.database = database
        self.llm_client = llm_client
        self.emoji_catalog = EmojiCatalog(database)
        self._emoji_learner = EmojiLearner(self)
        self._emoji_backfill = EmojiHistoryBackfill(self)
        self.agent = build_agent(settings=settings, database=database, llm_client=llm_client, discord_client=self)
        context = self.agent.context_builder
        self.memory_service = context.memory_service
        self.channel_alias_service = context.channel_alias_service
        self.member_alias_service = context.member_alias_service
        self.procedure_memory_service = context.procedure_memory_service
        self.reminder_service = self.agent.tools.executor.reminder_service
        # Per-request runtime state; preferences intentionally reset on restart.
        self._active_requests = ActiveRequestRegistry()
        self._reply_cooldowns: dict[tuple[int, int, int, str], float] = {}
        self._latency_debug_enabled_users: set[int] = set()
        self._memory_debug_enabled_users: set[int] = set()
        self._thinking_enabled_users: set[int] = set()
        self._depth_preferences: dict[int, AnswerProfile] = {}
        self._response_diagnostic_cache = ResponseDiagnosticCache()
        self._message_context_collector = MessageContextCollector(
            bot=self, channel_context_limit=settings.channel_context_limit,
        )
        self._invocation_policy = DiscordInvocationPolicy(
            modes=frozenset(settings.discord_invocation_modes),
            invocation_name=settings.discord_invocation_name,
            ambient_channel_ids=frozenset(settings.discord_ambient_channel_ids),
            ambient_cooldown_seconds=settings.discord_ambient_cooldown_seconds,
            configured_guild_id=settings.discord_guild_id,
            ambient_classifier=AmbientAddressednessClassifier(
                llm_client=llm_client, model=settings.openai_memory_model,
            ),
        )
        # Lifecycle-owned workers and tasks, closed in reverse dependency order by close().
        self._background_memory_writer = BackgroundMemoryWriter(
            settings=settings, database=database, memory_service=self.memory_service,
        )
        self._background_procedure_learner = (
            BackgroundProcedureLearner(database=database, service=self.procedure_memory_service)
            if self.procedure_memory_service is not None
            else None
        )
        self._sqlite_backup_worker = SQLiteBackupWorker(settings)
        self._changelog_service = ChangelogService(bot=self, database=database, settings=settings)
        self._tasks: dict[str, asyncio.Task[object]] = {}
        self._last_retention_run_at: datetime | None = None
        self._command_guild = discord.Object(id=settings.discord_guild_id) if settings.discord_guild_id else None
        register_bot_commands(self, guild=self._command_guild)

    def _spawn(self, name: str, coroutine: Coroutine[Any, Any, object]) -> None:
        if name in self._tasks:
            coroutine.close()
            return
        self._tasks[name] = asyncio.create_task(coroutine)

    async def setup_hook(self) -> None:
        self.add_view(reply_view(list(LABELS), persistent=True))
        self._spawn("market_policy_warmup", self.agent.tools.executor.market_page_client.warmup())
        await self.database.init_models()
        self._sqlite_backup_worker.start()
        await self._run_retention_maintenance(force=True)
        self._background_memory_writer.start()
        if self._background_procedure_learner is not None:
            self._background_procedure_learner.start()
        await self.tree.sync(guild=self._command_guild)
        self._spawn("reminder_poll", self._run_reminder_poll_loop())
        if self.settings.error_debug_channel_id is not None:
            self._spawn("daily_log_summary", _poll_forever(
                self,
                lambda: post_daily_logs_summary_if_due(self, database=self.database, settings=self.settings),
                interval=DAILY_LOG_SUMMARY_CHECK_SECONDS,
                failure="Daily debug log summary failed.",
            ))
        self._spawn("startup_changelog", self._changelog_service.post_startup())

    async def on_ready(self) -> None:
        LOGGER.info("Logged in as %s (%s)", self.user, self.user.id if self.user else "unknown")
        for guild in self.guilds:
            if not is_configured_guild(guild_id=guild.id, configured_guild_id=self.settings.discord_guild_id):
                continue
            try:
                await self.emoji_catalog.load(guild.id)
                self._emoji_backfill.start(guild)
            except Exception:
                LOGGER.exception("Could not load emoji catalog for guild %s.", guild.id)

    async def close(self) -> None:
        # Stop scheduled producers first so no new work reaches the workers being drained.
        tasks, self._tasks = list(self._tasks.values()), {}
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        await self._sqlite_backup_worker.close()
        await self._emoji_backfill.close()
        await self._emoji_learner.close()
        await self._background_memory_writer.close()
        if self._background_procedure_learner is not None:
            await self._background_procedure_learner.close()
        await self.agent.close()
        await super().close()

    async def _run_reminder_poll_loop(self) -> None:
        async def tick() -> None:
            self._response_diagnostic_cache.prune(now=datetime.now(timezone.utc))
            profiler = getattr(self, "_resource_profiler", None)
            if profiler is not None:
                profiler.sample_if_due()
            await self._dispatch_due_reminders()
            await self._run_retention_maintenance()

        await _poll_forever(self, tick, interval=self.settings.reminder_poll_seconds, failure="Reminder polling failed.")

    async def _dispatch_due_reminders(self) -> None:
        async with self.database.session() as session:
            due = await self.reminder_service.list_due_reminders(session, due_before=datetime.now(timezone.utc))
            delivered_any = False
            for reminder in due:
                if await self._deliver_reminder(reminder):
                    await self.reminder_service.mark_delivered(session, reminder, delivered_at=datetime.now(timezone.utc))
                    delivered_any = True
            if delivered_any:
                await session.commit()

    async def _run_retention_maintenance(self, *, force: bool = False) -> None:
        now = datetime.now(timezone.utc)
        last_run = self._last_retention_run_at
        if not force and last_run is not None and (now - last_run).total_seconds() < RETENTION_CHECK_INTERVAL_SECONDS:
            return
        usage_cutoff = now - timedelta(days=USAGE_EVENTS_RETENTION_DAYS)
        reminder_cutoff = now - timedelta(days=DELIVERED_REMINDER_RETENTION_DAYS)
        never_days = getattr(
            self.settings, "memory_retention_never_retrieved_days", MEMORY_RETENTION_NEVER_RETRIEVED_DAYS
        )
        stale_days = getattr(
            self.settings, "memory_retention_stale_retrieved_days", MEMORY_RETENTION_STALE_RETRIEVED_DAYS
        )
        usage_days = USAGE_EVENTS_RETENTION_DAYS
        async with self.database.session() as session:
            # (count, log template or None, extra log args); awaited in the original order.
            results: list[tuple[int, str | None, tuple[object, ...]]] = [
                (await prune_usage_events_before(session, cutoff=usage_cutoff),
                 "Pruned %s usage event(s) older than %s days.", (usage_days,)),
                (await prune_message_debug_events_before(session, cutoff=usage_cutoff),
                 "Pruned %s message debug event(s) older than %s days.", (usage_days,)),
                (await prune_agent_telemetry_before(session, cutoff=usage_cutoff),
                 "Pruned %s agent run/step/tool telemetry event(s) older than %s days.", (usage_days,)),
                (await prune_action_idempotency_before(session, cutoff=usage_cutoff),
                 "Pruned %s expired action idempotency key(s).", ()),
                (await prune_expired_response_diagnostics(session, now=now), None, ()),
                (await prune_expired_live_benchmark_attempts(session, now=now),
                 "Pruned %s expired live benchmark attempt(s).", ()),
                (await self.reminder_service.prune_delivered_before(session, cutoff=reminder_cutoff),
                 "Pruned %s delivered reminder(s) older than %s days.", (DELIVERED_REMINDER_RETENTION_DAYS,)),
            ]
            maintenance = await repair_memory_store(session, now=now)
            results += [
                (await self.memory_service.prune_stale_memories(
                    session,
                    now=now,
                    never_retrieved_older_than_days=never_days,
                    stale_retrieved_older_than_days=stale_days,
                ), "Pruned %s stale memory row(s) (never retrieved > %s days, or last retrieved > %s days).",
                 (never_days, stale_days)),
                (await self.memory_service.refresh_all_memory_snapshots(session, now=now), None, ()),
                (await self.procedure_memory_service.prune(session, now=now)
                 if self.procedure_memory_service is not None else 0,
                 "Pruned or retired %s procedural memory row(s).", ()),
            ]
            maintenance_counts = tuple(getattr(maintenance, field) for field in _MEMORY_MAINTENANCE_FIELDS)
            if any(count > 0 for count in (*(r[0] for r in results), *maintenance_counts)):
                await session.commit()
            if any(maintenance_counts):
                LOGGER.info(
                    "Memory maintenance deleted_sensitive=%s removed_profile_lines=%s "
                    "normalized_legacy=%s promoted_shared_config=%s migrated_watchlist_symbols=%s "
                    "retired_legacy_market_config=%s.",
                    *maintenance_counts,
                )
            for count, template, extra in results:
                if template is not None and count > 0:
                    LOGGER.info(template, count, *extra)
        self._last_retention_run_at = now

    async def _deliver_reminder(self, reminder) -> bool:
        if DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
            return False
        channel = self.get_channel(reminder.channel_id)
        try:
            if channel is None:
                channel = await self.fetch_channel(reminder.channel_id)
        except (discord.Forbidden, discord.HTTPException, discord.NotFound) as exc:
            DISCORD_OUTBOUND_CIRCUIT_BREAKER.record_exception(exc)
            LOGGER.warning("Failed to fetch reminder channel %s for reminder %s.", reminder.channel_id, reminder.id)
            return False
        lines = [
            f"<@{reminder.user_id}> reminder: {reminder.reminder_text}",
            f"Scheduled for <t:{int(reminder.remind_at.timestamp())}:F>.",
        ]
        if reminder.source_message_id is not None:
            link = format_discord_message_link(
                guild_id=reminder.guild_id, channel_id=reminder.channel_id, message_id=reminder.source_message_id,
            )
            lines.append(f"Original message: {link}")
        try:
            await channel.send(
                "\n".join(lines),
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, roles=False, users=[discord.Object(id=reminder.user_id)], replied_user=False,
                ),
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            DISCORD_OUTBOUND_CIRCUIT_BREAKER.record_exception(exc)
            LOGGER.warning("Failed to send reminder %s into channel %s.", reminder.id, reminder.channel_id)
            return False
        return True

    async def on_message(self, message: discord.Message) -> None:
        # Module globals are resolved per call so delivery primitives stay patchable.
        await handle_discord_message(
            self,
            message,
            try_send_typing_once=_try_send_typing_once,
            send_typing_while_pending=_send_typing_while_pending,
            edit_progress_or_reply=_edit_progress_or_reply,
        )

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if payload.emoji.id is None and str(payload.emoji).rstrip(_EMOJI_MODIFIERS) == THUMBS_DOWN:
            if (payload.guild_id and payload.member and not payload.member.bot
                    and is_configured_guild(guild_id=payload.guild_id, configured_guild_id=self.settings.discord_guild_id)):
                await report_message(self, payload.guild_id, payload.channel_id, payload.message_id,
                                     payload.user_id, payload.message_id, "Thumbs-down reaction")
            return
        try:
            await self._emoji_learner.schedule_reaction(payload)
        except Exception:
            LOGGER.exception("Could not observe emoji reaction in guild %s.", payload.guild_id)

    async def _remember_observed_members(self, message: discord.Message) -> None:
        await self._remember_member_objects(guild_id=message.guild.id, members=[message.author, *message.mentions])

    async def _remember_member_objects(self, *, guild_id: int, members: list[object]) -> None:
        aliases = self.member_alias_service
        if not any(aliases.needs_identity_update(guild_id=guild_id, member=member) for member in members):
            return
        try:
            async with self.database.session() as session:
                if await aliases.remember_observed_members(session, guild_id=guild_id, members=members):
                    await session.commit()
        except Exception:
            aliases.forget_observed_members(guild_id=guild_id, members=members)
            LOGGER.warning("Failed to retain Discord member identities for guild %s.", guild_id, exc_info=True)

    async def _handle_bad_bot_feedback(self, message: discord.Message) -> bool:
        return await handle_bad_bot_feedback(
            self,
            database=self.database,
            debug_channel_id=self.settings.error_debug_channel_id,
            persist_snapshots=bool(getattr(self.settings, "persist_bad_bot_diagnostics", False)),
            cache=self._response_diagnostic_cache,
            feedback_message=message,
        )

    async def _demote_response_procedures(self, metrics: dict[str, int | str]) -> int:
        if self.procedure_memory_service is None:
            return 0
        return await self.procedure_memory_service.demote_from_metrics(self.database, metrics)

    async def _handle_plsfix_request(self, message: discord.Message, prompt: str) -> None:
        admin_user_id = self.settings.discord_admin_user_id
        if admin_user_id is None:
            notice = "`plsfix` is disabled until `DISCORD_ADMIN_USER_ID` is configured."
        elif message.author.id != admin_user_id:
            notice = "`plsfix` is admin-only because it captures operational telemetry."
        elif self.settings.error_debug_channel_id is None:
            notice = "`ERROR_DEBUG_CHANNEL_ID` is not configured, so I have nowhere to post the bundle."
        else:
            sent = await send_plsfix_diagnostics(
                self,
                database=self.database,
                settings=self.settings,
                request=DiagnosticRequest(
                    guild_id=message.guild.id if message.guild is not None else None,
                    channel_id=message.channel.id,
                    user_id=message.author.id,
                    message_id=message.id,
                    message_url=message.jump_url,
                    prompt=prompt,
                ),
            )
            notice = (
                "Captured a `plsfix` diagnostics bundle in the debug channel."
                if sent
                else "I couldn't capture a `plsfix` diagnostics bundle."
            )
        await try_discord_request(
            lambda: message.reply(notice, mention_author=False),
            circuit_breaker=DISCORD_OUTBOUND_CIRCUIT_BREAKER,
        )

    def emoji_prompt(self, guild_id: int, text: str) -> str:
        guild = self.get_guild(guild_id)
        return self.emoji_catalog.prompt(guild, text) if guild else ""

    def _render_discord_emojis(self, text: str, guild: discord.Guild | None) -> str:
        if guild is None:
            return text
        catalog = getattr(self, "emoji_catalog", None)
        replacements = catalog.replacements(guild) if catalog is not None else guild_replacements(guild)
        return render_custom_emoji_aliases(text, replacements)


async def _poll_forever(bot: Any, step: Callable[[], Awaitable[object]], *, interval: float, failure: str) -> None:
    """Run one background step per interval after login until the client closes."""
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            await step()
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover - defensive path
            LOGGER.exception(failure)
        await asyncio.sleep(interval)


async def _try_send_typing_once(channel: object) -> None:
    if DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
        return
    try:
        trigger_typing = getattr(channel, "trigger_typing", None)
        if trigger_typing is not None:
            await trigger_typing()
        elif (typing := getattr(channel, "typing", None)) is not None:
            async with typing():
                pass
    except Exception as exc:
        DISCORD_OUTBOUND_CIRCUIT_BREAKER.record_exception(exc)
        LOGGER.debug("Discord typing indicator failed; continuing without it.", exc_info=True)


async def _send_typing_while_pending(channel: object, done: asyncio.Event, *, send_initial: bool = True) -> None:
    if send_initial:
        await _try_send_typing_once(channel)
    while not done.is_set():
        try:
            await asyncio.wait_for(done.wait(), timeout=TYPING_HEARTBEAT_SECONDS)
        except asyncio.TimeoutError:
            await _try_send_typing_once(channel)


async def _edit_progress_or_reply(
    source_message: discord.Message,
    progress_message: discord.Message | None,
    content: str,
    *,
    progress: DiscordResponseProgress | None = None,
) -> discord.Message | None:
    if DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
        return None
    if progress_message is not None:
        try:
            edited = await progress_message.edit(content=content)
        except (discord.Forbidden, discord.HTTPException, discord.NotFound) as exc:
            if DISCORD_OUTBOUND_CIRCUIT_BREAKER.record_exception(exc):
                return None
        else:
            if progress is not None:
                progress.mark_resolved()
            return edited
    try:
        return await source_message.reply(content, mention_author=False)
    except discord.HTTPException as exc:
        if DISCORD_OUTBOUND_CIRCUIT_BREAKER.record_exception(exc):
            return None
        raise
