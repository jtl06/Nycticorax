from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
import time
from typing import Any

import discord

from nycti.agent import AgentRequest
from nycti.diagnostics import is_plsfix_request
from nycti.discord.common import is_configured_guild
from nycti.discord.invocation import InvocationReason
from nycti.chat.contracts import AgentReply, StopReason
from nycti.chat.tool_io import WriteReceipts
from nycti.request_control import RequestBusy, RequestCancelled
from nycti.discord.progress import DiscordResponseProgress, _send_typing_while_pending, _try_send_typing_once
from nycti.discord.reply_delivery import DiscordReplyDelivery, edit_progress_or_reply, send_message_reply_chunks
from nycti.discord.reply_controls import reply_actions, reply_view
from nycti.discord.rate_limits import (
    DISCORD_OUTBOUND_CIRCUIT_BREAKER,
    try_discord_request,
)
from nycti.error_debug import (
    send_finalization_failure_debug,
    send_provider_recovery_debug,
    send_reply_generation_error_debug,
)
from nycti.feedback import is_bad_bot_feedback
from nycti.feedback_store import ResponseDiagnosticSnapshot, persist_response_diagnostic_snapshot
from nycti.formatting import append_debug_block, format_latency_debug_block
from nycti.message_context import clean_trigger_content
from nycti.progress import ResponseProgressPhase
from nycti.timing import elapsed_ms
from nycti.usage import record_message_debug_stats


LOGGER = logging.getLogger(__name__)
FALLBACK_PROMPT = "Reply naturally to the conversation above."
FAILED_REPLY = "I couldn't finish that request. Try again in a moment."


def select_human_mentioned_user_ids(
    mentions: Iterable[object],
    *,
    bot_user_id: int,
) -> list[int]:
    selected: list[int] = []
    for mentioned_user in mentions:
        user_id = getattr(mentioned_user, "id", None)
        if (
            not isinstance(user_id, int)
            or isinstance(user_id, bool)
            or user_id == bot_user_id
            or bool(getattr(mentioned_user, "bot", False))
            or user_id in selected
        ):
            continue
        selected.append(user_id)
    return selected


async def handle_discord_message(bot: Any, message: discord.Message) -> None:
    started = time.perf_counter()
    prompt = await _accepted_prompt(bot, message)
    if prompt is not None:
        await DiscordTurn(bot, message, prompt, started).run()


@dataclass(slots=True, repr=False)
class DiscordTurn:
    """Own one inbound request from admission through delivery and diagnostics."""

    bot: Any
    message: discord.Message
    prompt: str
    started: float
    progress: DiscordResponseProgress | None = field(init=False, default=None)
    writes: WriteReceipts = field(init=False, default_factory=WriteReceipts)
    context_lines: list[str] = field(init=False, default_factory=list)
    image_context_lines: list[str] = field(init=False, default_factory=list)
    context_metrics: dict[str, int] = field(init=False, default_factory=dict)
    context_fetch_ms: int = field(init=False, default=0)

    @property
    def guild_id(self) -> int:
        guild = self.message.guild
        if guild is None:
            raise RuntimeError("Discord turns are admitted only for guild messages.")
        return guild.id

    async def run(self) -> None:
        message = self.message
        key = (message.channel.id, message.author.id)
        try:
            response = await self.bot._active_requests.run(key, self._generate())
            if response is not None:
                await self._deliver(response)
        except RequestBusy:
            await try_discord_request(
                lambda: message.reply(
                    "You already have an active request in this channel. Use `/cancel` to stop it.",
                    mention_author=False,
                ),
                circuit_breaker=DISCORD_OUTBOUND_CIRCUIT_BREAKER,
            )
        except RequestCancelled:
            await edit_progress_or_reply(
                message, await self.progress.claim() if self.progress else None,
                self.writes.interrupted("Cancelled your active request."), progress=self.progress,
            )
        finally:
            if self.progress is not None:
                await self.progress.discard()

    async def _generate(self) -> AgentReply | None:
        bot, message = self.bot, self.message
        await _try_send_typing_once(message.channel)
        if DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
            return None
        catalog = getattr(bot, "emoji_catalog", None)
        self.progress = DiscordResponseProgress(
            message, emojis=catalog.replacements(message.guild) if catalog else None,
        ).start()
        done = asyncio.Event()
        typing = asyncio.create_task(_send_typing_while_pending(message.channel, done, send_initial=False))
        try:
            request = await self._prepare()
            return await bot.agent.respond(request) if request is not None else None
        except Exception as exc:
            LOGGER.exception("Reply generation failed for message %s in channel %s.", message.id, message.channel.id)
            await send_reply_generation_error_debug(
                bot, channel_id=bot.settings.error_debug_channel_id, message=message, exc=exc,
            )
            return AgentReply(self.writes.interrupted(FAILED_REPLY), {"agent_final_status": "failed"},
                              StopReason.PROVIDER_ERROR, "failed")
        finally:
            done.set()
            typing.cancel()
            await asyncio.gather(typing, return_exceptions=True)

    async def _prepare(self) -> AgentRequest | None:
        bot, message = self.bot, self.message
        started = time.perf_counter()
        self.context_lines, image_urls, self.image_context_lines, members = (
            await bot._message_context_collector.build_message_context_with_members(
                message, timing_metrics=self.context_metrics,
            )
        )
        member_started = time.perf_counter()
        await bot._remember_member_objects(guild_id=self.guild_id, members=members)
        self.context_metrics["ctx_member_write_ms"] = elapsed_ms(member_started)
        self.context_fetch_ms = elapsed_ms(started)
        if DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
            return None
        user_id = message.author.id
        return AgentRequest(
            guild_id=self.guild_id,
            channel_id=message.channel.id,
            user_id=user_id,
            user_name=message.author.display_name,
            user_global_name=message.author.global_name or message.author.name,
            mentioned_user_ids=select_human_mentioned_user_ids(message.mentions, bot_user_id=bot.user.id),
            prompt=self.prompt,
            context_lines=self.context_lines,
            image_attachment_urls=image_urls,
            image_context_lines=self.image_context_lines,
            source_message_id=message.id,
            request_started_at=self.started,
            writes=self.writes,
            depth_override=bot._depth_preferences.get(user_id),
            collect_memory_debug=user_id in bot._memory_debug_enabled_users,
            show_think_enabled=user_id in bot._thinking_enabled_users,
            progress=self.progress,
        )

    async def _deliver(self, response: AgentReply) -> None:
        bot, message, progress = self.bot, self.message, self.progress
        assert progress is not None
        user_id = message.author.id
        answer, metrics = response.text, response.metrics
        if metrics is not None:
            metrics.update(self.context_metrics)
        reply = answer
        if user_id in bot._latency_debug_enabled_users and metrics is not None:
            metrics.update(context_fetch_ms=self.context_fetch_ms, end_to_end_ms=elapsed_ms(self.started))
            reply = append_debug_block(reply, format_latency_debug_block(metrics), limit=None)
        send_started_at = time.perf_counter()
        await progress.advance(ResponseProgressPhase.DELIVERING)
        delivery = await send_message_reply_chunks(
            bot,
            message,
            bot._render_discord_emojis(reply, message.guild),
            progress_message=await progress.claim(),
            progress=progress,
            reports=response.reports,
            view=reply_view(reply_actions(response)),
        )
        ids = {
            "guild_id": self.guild_id,
            "channel_id": message.channel.id,
            "user_id": user_id,
            "source_message_id": message.id,
        }
        if delivery.complete and response.status not in {"failed", "fallback"}:
            self._schedule_learning(ids, response)
        if metrics is not None:
            metrics.update(
                reply_send_ms=elapsed_ms(send_started_at),
                context_fetch_ms=self.context_fetch_ms,
                end_to_end_ms=elapsed_ms(self.started),
                reply_delivery_complete=int(delivery.complete),
                reply_chunks_delivered=len(delivery.messages),
            )
            await self._record_turn(ids, answer, metrics, delivery)

    def _schedule_learning(self, ids: dict[str, int], response: AgentReply) -> None:
        """Queue background memory and procedure learning only after a complete successful delivery."""
        bot, metrics = self.bot, response.metrics
        bot._background_memory_writer.schedule(
            **ids,
            current_message=self.prompt,
            recent_context="\n".join(self.context_lines[-bot.settings.channel_context_limit :]),
            correction_context=response.correction_context,
        )
        learner = bot._background_procedure_learner
        queued = learner is not None and learner.schedule_from_reply(**ids, request_text=self.prompt, reply=response)
        if metrics is not None:
            metrics["procedure_learning_queued"] = int(queued)


    async def _record_turn(
        self, ids: dict[str, int], answer: str, metrics: dict[str, int | str], delivery: DiscordReplyDelivery,
    ) -> None:
        """Persist diagnostics for a delivered turn: bad-bot snapshot, debug stats and debug-channel notices."""
        bot, message = self.bot, self.message
        bot_message_ids = [sent.id for sent in delivery.messages if getattr(sent, "id", None) is not None]
        if delivery.complete and bot_message_ids:
            snapshot = ResponseDiagnosticSnapshot(
                captured_at=datetime.now(timezone.utc),
                guild_id=ids["guild_id"],
                channel_id=ids["channel_id"],
                source_message_id=ids["source_message_id"],
                source_message_url=message.jump_url,
                source_user_id=ids["user_id"],
                prompt=self.prompt,
                context_lines=tuple(self.context_lines),
                image_context_lines=tuple(self.image_context_lines),
                reply_text=answer,
                metrics=dict(metrics),
            )
            bot._response_diagnostic_cache.record(snapshot, bot_message_ids=bot_message_ids)
            await persist_response_diagnostic_snapshot(
                bot.database,
                snapshot=snapshot,
                enabled=bool(getattr(bot.settings, "persist_bad_bot_diagnostics", False)),
            )
        try:
            async with bot.database.session() as session:
                await record_message_debug_stats(session, metrics=metrics, **ids)
                await session.commit()
        except Exception:
            LOGGER.warning("Failed to record message debug timing stats.", exc_info=True)
        for send_debug in (send_provider_recovery_debug, send_finalization_failure_debug):
            await send_debug(bot, channel_id=bot.settings.error_debug_channel_id, message=message, metrics=metrics)


async def _accepted_prompt(bot: Any, message: discord.Message) -> str | None:
    """Apply guild, cooldown and invocation gates; return the agent prompt or None when handled."""
    if message.author.bot or message.guild is None or getattr(bot, "user", None) is None:
        return None
    if not is_configured_guild(guild_id=message.guild.id, configured_guild_id=bot.settings.discord_guild_id):
        return None
    if DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
        LOGGER.debug("Ignoring message %s while the Discord outbound cooldown is active.", message.id)
        return None
    await bot._remember_observed_members(message)
    catalog = getattr(bot, "emoji_catalog", None)
    if catalog is not None:
        try:
            await catalog.observe(message.guild.id, message.content)
            learner = getattr(bot, "_emoji_learner", None)
            if learner is not None:
                learner.schedule(message)
        except Exception:
            LOGGER.exception("Could not record observed emojis for guild %s.", message.guild.id)
    reason = await bot._invocation_policy.reason_for(message, bot_user=bot.user)
    if reason is None:
        return None
    if (
        reason is InvocationReason.REPLY
        and is_bad_bot_feedback(message.content)
        and await bot._handle_bad_bot_feedback(message)
    ):
        return None
    prompt = clean_trigger_content(
        message,
        bot_user_id=bot.user.id,
        invocation_name=bot.settings.discord_invocation_name,
        strip_invocation_name=reason is InvocationReason.EXPLICIT_NAME,
    ) or FALLBACK_PROMPT
    if is_plsfix_request(prompt):
        await bot._handle_plsfix_request(message, prompt)
        return None
    return prompt
