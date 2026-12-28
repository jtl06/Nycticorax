from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import replace
import logging
import time
from typing import TYPE_CHECKING

import discord

from nycti.agent import AgentRequest
from nycti.chat.contracts import AgentReply
from nycti.diagnostics import is_plsfix_request
from nycti.discord.channel_access import is_public_channel
from nycti.discord.common import is_configured_guild
from nycti.discord.invocation import InvocationReason
from nycti.discord.progress import DiscordResponseProgress, _send_typing_while_pending, _try_send_typing_once
from nycti.discord.reply_delivery import edit_progress_or_reply, send_message_reply_chunks
from nycti.discord.reply_controls import reply_actions, reply_view
from nycti.discord.rate_limits import DISCORD_OUTBOUND_CIRCUIT_BREAKER
from nycti.error_debug import send_reply_diagnostics
from nycti.feedback import handle_bad_bot_feedback, is_bad_bot_feedback
from nycti.formatting import append_debug_block, format_latency_debug_block, parse_discord_message_links
from nycti.message_context import clean_trigger_content
from nycti.progress import ResponseProgressPhase
from nycti.request_control import RequestBusy, RequestCancelled, RequestUpdates
from nycti.timing import elapsed_ms

if TYPE_CHECKING:
    from nycti.bot import NyctiBot


LOGGER = logging.getLogger(__name__)
FALLBACK_PROMPT = "Reply naturally to the conversation above."


def select_human_mentioned_user_ids(mentions: Iterable[object], *, bot_user_id: int) -> list[int]:
    return list(dict.fromkeys(
        uid for member in mentions
        if isinstance(uid := getattr(member, "id", None), int) and not isinstance(uid, bool)
        and uid != bot_user_id and not getattr(member, "bot", False)
    ))


class DiscordTurn:
    """Reserve through context and generation; delivery is no longer cancellable by the user."""

    def __init__(self, bot: NyctiBot, message: discord.Message, prompt: str, started: float) -> None:
        if message.guild is None:
            raise RuntimeError("Discord turns are admitted only for guild messages.")
        self.bot, self.message = bot, message
        self.updates = RequestUpdates(message.id)
        self.progress: DiscordResponseProgress | None = None
        self.context_metrics = {"context_fetch_ms": 0}
        author = message.author
        self.request = AgentRequest(
            guild_id=message.guild.id, channel_id=message.channel.id, user_id=author.id, source_message_id=message.id,
            user_name=author.display_name, user_global_name=author.global_name or author.name,
            prompt=prompt, request_started_at=started, updates=self.updates,
        )

    async def run(self) -> None:
        message, registry = self.message, self.bot._active_requests
        key = (message.channel.id, message.author.id)
        try:
            response = await registry.run(key, self._generate(), updates=self.updates)
            if response is not None:
                await self._deliver(response)
        except RequestBusy:
            notice = "You already have an active request in this channel. Use `/cancel` to stop it."
            await DISCORD_OUTBOUND_CIRCUIT_BREAKER.request(lambda: message.reply(notice, mention_author=False))
        except RequestCancelled:
            await edit_progress_or_reply(
                message, await self.progress.claim() if self.progress else None,
                self.request.writes.interrupted("Cancelled your active request."), progress=self.progress,
                view=reply_view([], undo=self.request.writes.undo),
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
        emojis = catalog.replacements(message.guild) if catalog else None

        def published(message_id: int) -> None:
            self.updates.progress_id = message_id

        self.progress = DiscordResponseProgress(message, emojis=emojis, on_publish=published).start()
        done = asyncio.Event()
        typing = asyncio.create_task(_send_typing_while_pending(message.channel, done, send_initial=False))
        try:
            started = time.perf_counter()
            context = await bot._message_context_collector.collect(
                message, timing_metrics=self.context_metrics,
            )
            member_started = time.perf_counter()
            assert self.request.guild_id is not None
            await bot._remember_member_objects(guild_id=self.request.guild_id, members=context.members)
            self.context_metrics.update(ctx_member_write_ms=elapsed_ms(member_started), context_fetch_ms=elapsed_ms(started))
            if DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
                return None
            user_id = self.request.user_id
            assert bot.user is not None
            self.request = replace(
                self.request, context_lines=context.lines, context_message_ids=context.message_ids,
                reply_report_symbols=context.reply_report_symbols,
                image_attachment_urls=context.image_urls, image_context_lines=context.image_lines,
                mentioned_user_ids=select_human_mentioned_user_ids(message.mentions, bot_user_id=bot.user.id),
                depth_override=bot._depth_preferences.get(user_id), progress=self.progress,
                collect_memory_debug=user_id in bot._memory_debug_enabled_users,
                show_think_enabled=user_id in bot._thinking_enabled_users,
            )
            return await bot.agent.respond(self.request)
        except Exception as exc:
            LOGGER.exception("Reply generation failed for message %s in channel %s.", message.id, message.channel.id)
            await send_reply_diagnostics(
                bot, channel_id=bot.settings.error_debug_channel_id, message=message, exc=exc,
            )
            return self.request.failed_reply()
        finally:
            done.set()
            typing.cancel()
            await asyncio.gather(typing, return_exceptions=True)

    async def _deliver(self, response: AgentReply) -> None:
        bot, message, progress = self.bot, self.message, self.progress
        request, metrics = self.request, response.metrics
        started = request.request_started_at
        assert progress is not None and started is not None
        reply = response.answer
        if metrics is not None:
            metrics.update(self.context_metrics)
            if self.updates.message_ids:
                metrics["_request_update_ids"] = ",".join(map(str, self.updates.message_ids))
            if request.user_id in bot._latency_debug_enabled_users:
                metrics["end_to_end_ms"] = elapsed_ms(started)
                reply = append_debug_block(reply, format_latency_debug_block(metrics), limit=None)
        send_started_at = time.perf_counter()
        await progress.advance(ResponseProgressPhase.DELIVERING)
        delivery = await send_message_reply_chunks(
            bot, message, bot._render_discord_emojis(reply, message.guild),
            progress_message=await progress.claim(), progress=progress,
            receipts=response.receipts, view=reply_view(reply_actions(response), undo=request.writes.undo),
        )
        bot.agent.after_delivery(
            request, response, complete=delivery.complete,
            public_source=is_public_channel(message.channel, getattr(message.guild, "default_role", None)),
            memory=bot._background_memory_writer, procedures=bot._background_procedure_learner,
        )
        if metrics is not None:
            metrics.update(
                reply_send_ms=elapsed_ms(send_started_at),
                end_to_end_ms=elapsed_ms(started),
                reply_delivery_complete=int(delivery.complete),
                reply_chunks_delivered=len(delivery.messages),
            )
            await bot.diagnostics.capture(
                request, response, source_url=message.jump_url,
                delivered_ids=[sent.id for sent in delivery.messages if getattr(sent, "id", None)] if delivery.complete else [],
            )
            await send_reply_diagnostics(bot, channel_id=bot.settings.error_debug_channel_id, message=message, metrics=metrics)


async def handle_discord_message(bot: NyctiBot, message: discord.Message) -> None:
    started = time.perf_counter()
    user = getattr(bot, "user", None)
    if message.author.bot or message.guild is None or user is None:
        return
    if not is_configured_guild(guild_id=message.guild.id, configured_guild_id=bot.settings.discord_guild_id):
        return
    if DISCORD_OUTBOUND_CIRCUIT_BREAKER.is_open:
        LOGGER.debug("Ignoring message %s while the Discord outbound cooldown is active.", message.id)
        return
    await bot._remember_member_objects(guild_id=message.guild.id, members=[message.author, *message.mentions])
    if (catalog := getattr(bot, "emoji_catalog", None)) is not None:
        try:
            await catalog.observe(message.guild.id, message.content)
            if (learner := getattr(bot, "_emoji_learner", None)) is not None:
                learner.schedule(message)
        except Exception:
            LOGGER.exception("Could not record observed emojis for guild %s.", message.guild.id)
    reason = await bot._invocation_policy.reason_for(message, bot_user=user)
    if reason is None:
        return
    if reason is InvocationReason.REPLY and is_bad_bot_feedback(message.content):
        if await handle_bad_bot_feedback(bot, message):
            return
    prompt = clean_trigger_content(
        message, bot_user_id=user.id, invocation_name=bot.settings.discord_invocation_name,
        strip_invocation_name=reason is InvocationReason.EXPLICIT_NAME,
    )
    if is_plsfix_request(prompt):
        await bot._handle_plsfix_request(message, prompt)
        return
    key = (message.channel.id, message.author.id)
    if (prompt and bot._active_requests.has_active(key) and not getattr(message, "attachments", None)
            and not parse_discord_message_links(message.content, guild_id=message.guild.id)
            and bot._active_requests.steer(key, message.id, prompt,
                                           reply_to=getattr(getattr(message, "reference", None), "message_id", None))):
        return
    await DiscordTurn(bot, message, prompt or FALLBACK_PROMPT, started).run()
