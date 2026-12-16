"""Read-only follow-ups bound to the delivered message. Only successful refreshes are shared."""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import time
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import discord

from nycti.request_control import RequestCancelled
from nycti.agent import AgentRequest
from nycti.chat.contracts import AgentReply
from nycti.chat.tool_io import RequestScope
from nycti.chat.evidence import PUBLIC_SOURCE_TOOL_NAMES
from nycti.chat.tool_eligibility import READ_ONLY_TOOL_NAMES
from nycti.chat.tools.stock_workflows import MarketReportArguments
from nycti.discord.common import is_configured_guild
from nycti.discord.reply_delivery import send_interaction_reply_chunks
from nycti.feedback import find_response_snapshot, record_response_feedback
from nycti.llm.tool_calls import LLMToolCall
from nycti.market_receipts import RECEIPTS_KEY
from nycti.usage import record_standalone_event, tool_event

if TYPE_CHECKING:
    from nycti.bot import NyctiBot

LOGGER = logging.getLogger(__name__)
LABELS = {"refresh": "Refresh", "performance": "Performance", "drawdown": "Drawdown",
          "sources": "Sources", "research": "Dig deeper", "summary": "Summarize",
          "retry": "Retry", "report": "Report"}
_READS = READ_ONLY_TOOL_NAMES - {"channel_ctx", "memory_search"}
_MARKET_ACTIONS = ("refresh", "performance", "drawdown")


@dataclass(frozen=True, slots=True)
class _SharedRefresh:
    text: str


def _market_actions(symbols: object, session: object, view: object, period: object) -> dict[str, str]:
    """Only validated, explicit baskets may be replayed under another member's identity."""
    actions = {}
    for action in _MARKET_ACTIONS:
        refresh = action == "refresh"
        payload = {
            "symbols": symbols, "session": session if refresh else "latest",
            "view": view if refresh else action, "period": period or "1mo", "display": "text", "finish": True,
        }
        parsed = MarketReportArguments.from_payload(payload)
        if parsed and parsed.symbols:
            actions[action] = json.dumps(payload)
    return actions


def _answer_actions(text: str, tools: frozenset[str], sources: tuple[str, ...]) -> dict[str, str]:
    actions = {}
    if sources:
        actions["sources"] = "\n".join(f"<{url}>" for url in sources)
    if tools & PUBLIC_SOURCE_TOOL_NAMES:
        actions["research"] = ""
    if len(text) >= 600:
        actions["summary"] = ""
    return actions


def reply_actions(reply: AgentReply) -> dict[str, str]:
    if reply.status in {"fallback", "failed"}:
        return {"retry": "", "report": ""}
    if not reply.reports:
        return _answer_actions(reply.text, reply.successful_tools, reply.sources)
    if len(reply.reports) != 1:
        return {}
    receipt, = reply.reports
    report = receipt.report
    return _market_actions(list(receipt.symbols), report.requested_session, report.view, report.period)


def snapshot_actions(snapshot) -> dict[str, str]:
    """Read the durable follow-up fields, including snapshots sent before this process started."""
    metrics = snapshot.metrics
    if metrics.get("agent_final_status") in {"fallback", "failed"}:
        return {"retry": "", "report": ""}
    if RECEIPTS_KEY not in metrics:
        return _answer_actions(
            snapshot.reply_text, frozenset(str(metrics.get("agent_successful_tool_sequence", "")).split(", ")),
            tuple(str(metrics.get("_reply_sources", "")).splitlines()),
        )
    try:
        receipts = json.loads(metrics[RECEIPTS_KEY])
    except (ValueError, TypeError):
        return {}
    if not isinstance(receipts, list) or len(receipts) != 1 or not isinstance(receipts[0], dict):
        return {}
    receipt = receipts[0]
    return _market_actions(receipt.get("requested_symbols"), receipt.get("requested_session"),
                           receipt.get("view", "quotes"), receipt.get("period"))


class _ReplyButton(discord.ui.Button[discord.ui.View]):
    def __init__(self, action: str):
        super().__init__(label=LABELS[action], custom_id=f"nycti:reply:{action}")
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        await handle_click(self.action, interaction)


def reply_view(actions: list[str] | dict[str, str], *, persistent: bool = False) -> discord.ui.View | None:
    if not actions:
        return None
    # A single persistent dispatcher handles old messages after timeout/restart.
    # Per-message views keep neither a snapshot nor a reference to the message.
    view = discord.ui.View(timeout=None if persistent else 120)
    for action in actions:
        view.add_item(_ReplyButton(action))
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
    bot = cast("NyctiBot", interaction.client)
    message = interaction.message
    if (not interaction.guild_id or not message or not bot.user or message.author.id != bot.user.id or interaction.user.bot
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
    actions = snapshot_actions(snapshot) if snapshot else {}
    if action not in actions:
        return "That follow-up expired. Ask me again in chat."
    if action == "report":
        result = await report_message(bot, interaction.guild_id, interaction.channel_id,
                                      interaction.message.id, interaction.user.id, interaction.id, "Report button")
        return "Logged for review." if result.logged else "I couldn't log that reply."
    if action == "sources":
        return actions[action]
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
    try:
        result = await bot._active_requests.run(key, _follow_up(bot, interaction, snapshot, action, actions[action]))
        if result is None:
            bot._reply_cooldowns.pop(cooldown, None)
            if action == "refresh":
                return "No prices were available for that basket and session."
            return f"{LABELS[action]} needs more price history than I could retrieve for this basket."
        return result
    except RequestCancelled:
        return "Cancelled."


async def _follow_up(bot, interaction, snapshot, action: str, arguments: str) -> str | _SharedRefresh | None:
    user = interaction.user
    scope = dict(guild_id=interaction.guild_id, channel_id=interaction.channel_id,
                 user_id=user.id, source_message_id=interaction.id)
    if action in _MARKET_ACTIONS:
        if not arguments:
            return "I couldn't recover that basket."
        outcome, = await bot.agent.tools.run(
            [LLMToolCall(uuid4().hex, "market_report", arguments)], scope=RequestScope(**scope), timeout_seconds=45,
        )
        # A button bypasses the model loop and has no batched telemetry writer.
        await record_standalone_event(
            bot.database, tool_event, tool_name="market_report", status=outcome.result.status, latency_ms=outcome.latency_ms,
            guild_id=interaction.guild_id, channel_id=interaction.channel_id, user_id=user.id,
        )
        if not outcome.result.direct_reply:
            LOGGER.warning("Market follow-up unavailable action=%s status=%s latency_ms=%s",
                           action, outcome.result.status, outcome.latency_ms)
            return None
        return _SharedRefresh(outcome.result.direct_reply) if action == "refresh" else outcome.result.direct_reply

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
