from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime, timezone
import logging
import time
from typing import Any

import discord

from nycti.agent import AgentRequest
from nycti.bot_support import select_human_mentioned_user_ids
from nycti.diagnostics import is_plsfix_request
from nycti.discord.common import is_configured_guild
from nycti.discord.invocation import InvocationReason
from nycti.discord.progress import DiscordResponseProgress
from nycti.discord.reply_delivery import DiscordReplyDelivery, send_message_reply_chunks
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
from nycti.feedback import (
    ResponseDiagnosticSnapshot,
    is_bad_bot_feedback,
    persist_response_diagnostic_snapshot,
)
from nycti.formatting import append_debug_block, format_latency_debug_block
from nycti.message_context import clean_trigger_content
from nycti.progress import ResponseProgressPhase
from nycti.timing import elapsed_ms
from nycti.market_receipts import RECEIPTS_KEY
from nycti.usage import record_message_debug_stats


LOGGER = logging.getLogger(__name__)
TypingOnce = Callable[[object], Awaitable[None]]
TypingLoop = Callable[..., Awaitable[None]]
EditOrReply = Callable[..., Awaitable[discord.Message | None]]
FALLBACK_PROMPT = "Reply naturally to the conversation above."
FAILED_REPLY = "I couldn't finish that request. Try again in a moment."


async def handle_discord_message(
    bot: Any,
    message: discord.Message,
    *,
    try_send_typing_once: TypingOnce,
    send_typing_while_pending: TypingLoop,
    edit_progress_or_reply: EditOrReply,
) -> None:
    """Gate one inbound message, then run, deliver and record exactly one agent turn."""
    request_started_at = time.perf_counter()
    prompt = await _accepted_prompt(bot, message)
    if prompt is None:
        return
    request_key = (message.channel.id, message.author.id)
    if bot._active_requests.has_active(request_key):
        await try_discord_request(
            lambda: message.reply(
                "You already have an active request in this channel. Use `/cancel` to stop it.",
                mention_author=False,
            ),
            circuit_breaker=DISCORD_OUTBOUND_CIRCUIT_BREAKER,
        )
        return

    await try_send_typing_once(message.channel)
    if DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
        return
    typing_done = asyncio.Event()
    typing_task = asyncio.create_task(send_typing_while_pending(message.channel, typing_done, send_initial=False))
    catalog = getattr(bot, "emoji_catalog", None)
    progress = DiscordResponseProgress(
        message, emojis=catalog.replacements(message.guild) if catalog else None,
    ).start()
    try:
        context_started_at = time.perf_counter()
        context_metrics: dict[str, int] = {}
        (
            context_lines,
            image_urls,
            image_context_lines,
            context_members,
        ) = await bot._message_context_collector.build_message_context_with_members(
            message, timing_metrics=context_metrics,
        )
        member_write_started_at = time.perf_counter()
        await bot._remember_member_objects(guild_id=message.guild.id, members=context_members)
        context_metrics["ctx_member_write_ms"] = elapsed_ms(member_write_started_at)
        if DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
            return
        context_fetch_ms = elapsed_ms(context_started_at)
        user_id = message.author.id
        task = bot._active_requests.start(request_key, bot.agent.respond(AgentRequest(
            guild_id=message.guild.id,
            channel_id=message.channel.id,
            user_id=user_id,
            user_name=message.author.display_name,
            user_global_name=message.author.global_name or message.author.name,
            mentioned_user_ids=select_human_mentioned_user_ids(message.mentions, bot_user_id=bot.user.id),
            prompt=prompt,
            context_lines=context_lines,
            image_attachment_urls=image_urls,
            image_context_lines=image_context_lines,
            source_message_id=message.id,
            request_started_at=request_started_at,
            depth_override=bot._depth_preferences.get(user_id),
            collect_memory_debug=user_id in bot._memory_debug_enabled_users,
            show_think_enabled=user_id in bot._thinking_enabled_users,
            progress=progress,
        )))
        try:
            response = await task
            answer, metrics = response.text, response.metrics
            correction_context, final_status = response.correction_context, response.status
        except asyncio.CancelledError:
            await edit_progress_or_reply(
                message, await progress.claim(), "Cancelled your active request.", progress=progress,
            )
            return
        except Exception as exc:
            LOGGER.exception("Reply generation failed for message %s in channel %s.", message.id, message.channel.id)
            await send_reply_generation_error_debug(
                bot, channel_id=bot.settings.error_debug_channel_id, message=message, exc=exc,
            )
            answer, metrics = FAILED_REPLY, {"agent_final_status": "failed"}
            final_status, correction_context = "failed", False
        finally:
            bot._active_requests.clear(request_key, task)

        if metrics is not None:
            metrics.update(context_metrics)
        reply = answer
        if user_id in bot._latency_debug_enabled_users and metrics is not None:
            metrics.update(context_fetch_ms=context_fetch_ms, end_to_end_ms=elapsed_ms(request_started_at))
            reply = append_debug_block(reply, format_latency_debug_block(metrics), limit=None)
        send_started_at = time.perf_counter()
        await progress.advance(ResponseProgressPhase.DELIVERING)
        delivery = await send_message_reply_chunks(
            bot,
            message,
            bot._render_discord_emojis(reply, message.guild),
            progress_message=await progress.claim(),
            progress=progress,
            market_receipts_json=str(metrics.get(RECEIPTS_KEY, "[]")) if metrics else "[]",
            view=reply_view(reply_actions(metrics or {}, answer)),
        )
        ids = {
            "guild_id": message.guild.id,
            "channel_id": message.channel.id,
            "user_id": user_id,
            "source_message_id": message.id,
        }
        if delivery.complete and final_status not in {"failed", "fallback"}:
            _schedule_learning(bot, ids, prompt, context_lines, correction_context, metrics)
        if metrics is not None:
            metrics.update(
                reply_send_ms=elapsed_ms(send_started_at),
                context_fetch_ms=context_fetch_ms,
                end_to_end_ms=elapsed_ms(request_started_at),
                reply_delivery_complete=int(delivery.complete),
                reply_chunks_delivered=len(delivery.messages),
            )
            await _record_turn(bot, message, ids, prompt, context_lines, image_context_lines, answer, metrics, delivery)
    finally:
        try:
            await progress.discard()
        finally:
            typing_done.set()
            typing_task.cancel()
            with suppress(asyncio.CancelledError):
                await typing_task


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


def _schedule_learning(
    bot: Any,
    ids: dict[str, int],
    prompt: str,
    context_lines: list[str],
    correction_context: bool,
    metrics: dict[str, int | str] | None,
) -> None:
    """Queue background memory and procedure learning only after a complete successful delivery."""
    bot._background_memory_writer.schedule(
        **ids,
        current_message=prompt,
        recent_context="\n".join(context_lines[-bot.settings.channel_context_limit :]),
        correction_context=correction_context,
    )
    learner = bot._background_procedure_learner
    queued = learner is not None and learner.schedule_from_metrics(**ids, request_text=prompt, metrics=metrics)
    if metrics is not None:
        metrics["procedure_learning_queued"] = int(queued)


async def _record_turn(
    bot: Any,
    message: discord.Message,
    ids: dict[str, int],
    prompt: str,
    context_lines: list[str],
    image_context_lines: list[str],
    answer: str,
    metrics: dict[str, int | str],
    delivery: DiscordReplyDelivery,
) -> None:
    """Persist diagnostics for a delivered turn: bad-bot snapshot, debug stats and debug-channel notices."""
    bot_message_ids = [sent.id for sent in delivery.messages if getattr(sent, "id", None) is not None]
    if delivery.complete and bot_message_ids:
        snapshot = ResponseDiagnosticSnapshot(
            captured_at=datetime.now(timezone.utc),
            guild_id=ids["guild_id"],
            channel_id=ids["channel_id"],
            source_message_id=ids["source_message_id"],
            source_message_url=message.jump_url,
            source_user_id=ids["user_id"],
            prompt=prompt,
            context_lines=tuple(context_lines),
            image_context_lines=tuple(image_context_lines),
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
