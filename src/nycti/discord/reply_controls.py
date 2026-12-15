"""Read-only follow-ups bound to the delivered message. Only successful refreshes are shared."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from functools import partial
import json
import logging
import time
from uuid import uuid4

import discord

from nycti.agent import AgentRequest
from nycti.chat.run_state import AgentPermissions
from nycti.chat.tool_eligibility import READ_ONLY_TOOL_NAMES
from nycti.chat.tools.stock_workflows import parse_market_report
from nycti.discord.common import is_configured_guild
from nycti.discord.reply_delivery import send_interaction_reply_chunks
from nycti.feedback import find_response_snapshot, record_response_feedback
from nycti.llm.tool_calls import LLMToolCall
from nycti.market_receipts import RECEIPTS_KEY

LOGGER = logging.getLogger(__name__)
LABELS = {"refresh": "Refresh", "performance": "Performance", "drawdown": "Drawdown",
          "sources": "Sources", "research": "Dig deeper", "summary": "Summarize",
          "retry": "Retry", "report": "Report"}
_READS = READ_ONLY_TOOL_NAMES - {"channel_ctx", "memory_search"}
_MARKET_ACTIONS = ("refresh", "performance", "drawdown")


@dataclass(frozen=True, slots=True)
class _SharedRefresh:
    text: str


def market_arguments(metrics: dict, action: str) -> str | None:
    try:
        receipts = json.loads(metrics.get(RECEIPTS_KEY, "[]"))
    except (ValueError, TypeError):
        return None
    if not isinstance(receipts, list) or len(receipts) != 1 or not isinstance(receipts[0], dict):
        return None
    receipt = receipts[0]
    refresh = action == "refresh"
    args = json.dumps({
        "symbols": receipt.get("requested_symbols"),
        "session": receipt.get("requested_session") if refresh else "latest",
        "view": receipt.get("view", "quotes") if refresh else action,
        "period": receipt.get("period") or "1mo",
        "display": "text", "finish": True,
    })
    parsed = parse_market_report(args)
    return args if parsed and parsed.symbols else None


def reply_actions(metrics: dict, answer: str) -> list[str]:
    if metrics.get("agent_final_status") in {"fallback", "failed"}:
        return ["retry", "report"]
    if RECEIPTS_KEY in metrics:
        return [key for key in _MARKET_ACTIONS if market_arguments(metrics, key)]
    actions = []
    if metrics.get("_reply_sources"):
        actions.append("sources")
    tools = set(str(metrics.get("agent_successful_tool_sequence", "")).split(", "))
    if tools & {"web", "deep_research", "url_extract", "browser_extract"}:
        actions.append("research")
    if len(answer) >= 600:
        actions.append("summary")
    return actions


def reply_view(actions: list[str], *, persistent: bool = False) -> discord.ui.View | None:
    if not actions:
        return None
    # A single persistent dispatcher handles old messages after timeout/restart.
    # Per-message views keep neither a snapshot nor a reference to the message.
    view = discord.ui.View(timeout=None if persistent else 120)
    for action in actions:
        button = discord.ui.Button(label=LABELS[action], custom_id=f"nycti:reply:{action}")
        button.callback = partial(handle_click, action)
        view.add_item(button)
    return view


async def report_message(bot, guild_id, channel_id, message_id, user_id, event_id, text):
    return await record_response_feedback(
        bot, database=bot.database, debug_channel_id=bot.settings.error_debug_channel_id,
        persist_snapshots=bot.settings.persist_bad_bot_diagnostics, cache=bot._response_diagnostic_cache,
        guild_id=guild_id, channel_id=channel_id, reference_message_id=message_id,
        feedback_message_id=event_id, feedback_user_id=user_id, feedback_text=text,
        feedback_message_url=f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}",
    )


async def handle_click(action: str, interaction: discord.Interaction) -> None:
    bot = interaction.client
    message = interaction.message
    if (not interaction.guild_id or not message or message.author.id != bot.user.id or interaction.user.bot
            or not is_configured_guild(guild_id=interaction.guild_id, configured_guild_id=bot.settings.discord_guild_id)):
        return
    # A thinking deferral fixes the first follow-up's visibility before we know the outcome.
    if action == "refresh":
        await interaction.response.defer(thinking=False)
    else:
        await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        result = await _dispatch(bot, interaction, action)
    except Exception:
        LOGGER.exception("Reply action %s failed for message %s", action, message.id)
        result = "I couldn't finish that follow-up. Please try again."
    if isinstance(result, _SharedRefresh):
        await send_interaction_reply_chunks(interaction, result.text, ephemeral=False)
    else:
        await send_interaction_reply_chunks(interaction, result, ephemeral=True)


async def _dispatch(bot, interaction, action: str) -> str | _SharedRefresh:
    snapshot = await find_response_snapshot(
        database=bot.database, cache=bot._response_diagnostic_cache, guild_id=interaction.guild_id,
        channel_id=interaction.channel_id, reference_message_id=interaction.message.id,
        persist_snapshots=bot.settings.persist_bad_bot_diagnostics,
    )
    if not snapshot or action not in reply_actions(snapshot.metrics, snapshot.reply_text):
        return "That follow-up expired. Ask me again in chat."
    if action == "report":
        result = await report_message(bot, interaction.guild_id, interaction.channel_id,
                                      interaction.message.id, interaction.user.id, interaction.id, "Report button")
        return "Logged for review." if result.logged else "I couldn't log that reply."
    if action == "sources":
        return "\n".join(f"<{url}>" for url in snapshot.metrics["_reply_sources"].splitlines())
    key = (interaction.channel_id, interaction.user.id)
    if bot._active_requests.has_active(key):
        return "You already have a request running in this channel."
    # Market tabs are independent. Keep one shared cooldown for paid model work.
    cooldown = (*key, interaction.message.id, action) if action in _MARKET_ACTIONS else (*key, 0, "model")
    now = time.monotonic()
    if bot._reply_cooldowns.get(cooldown, 0) > now:
        return "Give it a few seconds before trying again."
    bot._reply_cooldowns = {k: expiry for k, expiry in bot._reply_cooldowns.items() if expiry > now}
    bot._reply_cooldowns[cooldown] = now + 10
    task = bot._active_requests.start(key, _follow_up(bot, interaction, snapshot, action))
    try:
        result = await task
        if result is None:
            bot._reply_cooldowns.pop(cooldown, None)
            if action == "refresh":
                return "No prices were available for that basket and session."
            return f"{LABELS[action]} needs more price history than I could retrieve for this basket."
        return result
    except asyncio.CancelledError:
        if not task.cancelled() or asyncio.current_task().cancelling():
            raise
        return "Cancelled."
    finally:
        bot._active_requests.clear(key, task)


async def _follow_up(bot, interaction, snapshot, action: str) -> str | _SharedRefresh | None:
    user = interaction.user
    scope = dict(guild_id=interaction.guild_id, channel_id=interaction.channel_id,
                 user_id=user.id, source_message_id=interaction.id)
    if action in _MARKET_ACTIONS:
        arguments = market_arguments(snapshot.metrics, action)
        if not arguments:
            return "I couldn't recover that basket."
        async with asyncio.timeout(45):
            outcome, = await bot.agent.tools.run(
                [LLMToolCall(uuid4().hex, "market_report", arguments)], **scope,
                # No agent run will flush deferred tool telemetry for a button.
                permissions=AgentPermissions(), run_id="", step_index=1,
            )
        if not outcome.direct_reply:
            LOGGER.warning("Market follow-up unavailable action=%s status=%s latency_ms=%s",
                           action, outcome.status, outcome.latency_ms)
            return None
        return _SharedRefresh(outcome.direct_reply) if action == "refresh" else outcome.direct_reply

    prompt = snapshot.prompt
    context, images, labels = [], [], []
    if action == "retry":
        # Rebuild linked context under today's permissions, never replay a diagnostic dump.
        try:
            original = await interaction.channel.fetch_message(snapshot.source_message_id)
        except (discord.NotFound, discord.Forbidden):
            return "I can't read the original request anymore."
        if original.author.id != snapshot.source_user_id or original.edited_at:
            return "That request changed. Please ask again in chat."
        context, images, labels = await bot._message_context_collector.build_message_context(original, requester=user)
    elif action == "summary":
        prompt = "Summarize your previous answer in one or two sentences. Keep its caveats."
        context = ["Nycti: " + snapshot.reply_text[:6000]]
    elif action == "research":
        # Other members can expand the answer without recovering the original prompt.
        prompt = "Research your previous answer further. Verify the key claims and add new findings."
        if user.id == snapshot.source_user_id:
            prompt += "\nOriginal question: " + snapshot.prompt
        context = ["Nycti: " + snapshot.reply_text[:3000]]
    answer = await bot.agent.respond(AgentRequest(
        **scope, user_name=user.display_name, user_global_name=user.global_name or user.name,
        prompt=prompt, context_lines=context, include_memories=False,
        image_attachment_urls=images, image_context_lines=labels,
        depth_override="deep" if action == "research" else None,
        tool_allowlist=frozenset() if action == "summary" else _READS,
    ))
    return bot._render_discord_emojis(answer.text, interaction.guild)
