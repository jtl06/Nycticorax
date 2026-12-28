"""Reply controls: public refreshes, private reads and ephemeral owner-only undo."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import time
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import discord

from nycti.request_control import MAX_UPDATES, RequestCancelled
from nycti.agent import AgentRequest
from nycti.chat.contracts import AgentReply
from nycti.chat.tool_io import RequestScope, ToolStatus
from nycti.chat.tools.registry import PUBLIC_SOURCE_TOOL_NAMES
from nycti.chat.tool_eligibility import READ_ONLY_TOOL_NAMES
from nycti.chat.tools.stock_workflows import MarketReportArguments
from nycti.discord.common import is_configured_guild
from nycti.discord.reply_delivery import send_interaction_reply_chunks, send_message_reply_chunks, send_private_report
from nycti.feedback import report_message
from nycti.feedback_store import ResponseDiagnosticSnapshot
from nycti.llm.tool_calls import LLMToolCall
from nycti.market_receipts import RECEIPTS_KEY, receipt_payload, serialize_receipts
from nycti.market_models import finite_number
from nycti.market_reports import MarketReceipt
from nycti.memory.undo import SettingsUndo, UNDO_SECONDS
from nycti.message_context import clean_trigger_content
from nycti.usage import record_standalone_event, tool_event

if TYPE_CHECKING:
    from nycti.bot import NyctiBot

LOGGER = logging.getLogger(__name__)
LABELS = {"refresh": "Refresh", "my_stocks": "My Stocks", "performance": "Performance", "drawdown": "Drawdown",
          "relative": "vs Market",
          "sources": "Sources", "research": "Dig deeper", "summary": "Summarize",
          "retry": "Retry", "report": "Report", "expand": "Expand", "why": "Why?"}
_READS = READ_ONLY_TOOL_NAMES - {"channel_ctx", "memory_search"}
_BASKET_ACTIONS = ("refresh", "performance", "drawdown", "relative")
_MARKET_ACTIONS = {*_BASKET_ACTIONS, "my_stocks"}


def _movers(report: dict, symbols: tuple[str, ...]) -> str:
    """Only public, measured moves within this report. No saved profile or prior request."""
    rows = report.get("rows")
    if report.get("view") != "quotes" or not isinstance(rows, list):
        return ""
    movers = [
        row for row in rows if isinstance(row, dict) and row.get("symbol") in symbols
        and finite_number(row.get("price")) and row["price"] > 0
        and finite_number(row.get("percent")) and abs(row["percent"]) >= 0.005
    ]
    ranked = sorted(movers, key=lambda row: -abs(row["percent"]))[:2]
    return "\n".join(
        f"{row['symbol']} {row['percent']:+.2f}% {row.get('basis', '')} "
        f"({row.get('session', '')}, {row.get('timestamp', '')})" for row in ranked
    )


def _actions(
    status: object, text: str, tools: frozenset[str], sources: list[str] | tuple[str, ...], reports: object,
) -> dict[str, str]:
    """Use the same policy for a fresh reply and the stored copy behind a button."""
    if status in {"fallback", "failed"}:
        return {"retry": "", "report": ""}
    actions: dict[str, str] = {}
    if reports is None or (isinstance(reports, list) and reports and all(
        isinstance(r, dict) and r.get("view") == "earnings" for r in reports
    )):
        if sources:
            actions["sources"] = "\n".join(f"<{url}>" for url in sources)
        if tools & PUBLIC_SOURCE_TOOL_NAMES:
            actions["research"] = ""
        if len(text) >= 600:
            actions["summary"] = ""
        elif len(text.strip()) >= 60 and tools <= _READS:
            actions["expand"] = ""
        return actions

    # Never reconstruct a missing basket from the clicking member's personal settings.
    if not isinstance(reports, list) or len(reports) != 1 or not isinstance(reports[0], dict):
        return {}
    report = reports[0]
    movers = ""
    for action in _BASKET_ACTIONS:
        payload = {
            "symbols": report.get("requested_symbols"),
            "session": report.get("requested_session") if action == "refresh" else "latest",
            "view": report.get("view", "quotes") if action == "refresh" else action,
            "period": report.get("period") or ("1d" if action == "relative" else "1mo"), "finish": True,
            "display": report.get("display", "image") if action == "refresh" else "image",
        }
        parsed = MarketReportArguments.from_payload(payload)
        if parsed and parsed.symbols:
            actions[action] = json.dumps(payload)
            if action == "refresh":
                actions["my_stocks"] = json.dumps({"symbols": [], "session": "latest", "view": "quotes",
                                                  "display": "image", "finish": True})
                movers = _movers(report, parsed.symbols)
    if "refresh" in actions and movers:
        actions["why"] = movers
    return actions


def reply_actions(reply: AgentReply) -> dict[str, str]:
    return _actions(reply.status, reply.text, reply.successful_tools, reply.sources,
                    [receipt_payload(r) for r in reply.reports] or None)


def _reports(metrics: dict) -> list | None:
    if RECEIPTS_KEY not in metrics:
        return None
    try:
        reports = json.loads(metrics[RECEIPTS_KEY])
        return reports if isinstance(reports, list) else []
    except (ValueError, TypeError):
        return []


def snapshot_actions(snapshot) -> dict[str, str]:
    metrics = snapshot.metrics
    reports = _reports(metrics)
    return _actions(
        metrics.get("agent_final_status"), getattr(snapshot, "reply_text", ""),
        frozenset(str(metrics.get("agent_successful_tool_sequence", "")).split(", ")) - {"", "(none)"},
        str(metrics.get("_reply_sources", "")).splitlines(), reports,
    )


class _ReplyButton(discord.ui.Button[discord.ui.View]):
    def __init__(self, action: str):
        super().__init__(label=LABELS[action], custom_id=f"nycti:reply:{action}")
        self.action = action

    async def callback(self, interaction: discord.Interaction) -> None:
        await handle_click(self.action, interaction)


class _UndoButton(discord.ui.Button[discord.ui.View]):
    def __init__(self, undo: SettingsUndo | None):
        super().__init__(label="Undo", custom_id="nycti:reply:undo")
        self.undo = undo

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = cast("NyctiBot", interaction.client)
        if (not interaction.guild_id or not interaction.message or not bot.user or interaction.user.bot
                or interaction.message.author.id != bot.user.id
                or not is_configured_guild(guild_id=interaction.guild_id, configured_guild_id=bot.settings.discord_guild_id)):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        notice = "That undo expired."
        if self.undo:
            try:
                notice = await self.undo.restore(bot.database, user_id=interaction.user.id,
                                                 guild_id=interaction.guild_id, channel_id=interaction.channel_id)
            except Exception:
                LOGGER.exception("Undo failed for message %s", interaction.message.id)
                notice = "I couldn't verify the undo. Check your settings."
        await send_interaction_reply_chunks(interaction, notice, ephemeral=True)


def reply_view(actions: list[str] | dict[str, str], *, persistent: bool = False,
               undo: SettingsUndo | None = None) -> discord.ui.View | None:
    if not actions and not undo:
        return None
    # Persistent dispatch only knows how to report an expired undo, never reconstruct one.
    view = discord.ui.View(timeout=None if persistent else UNDO_SECONDS)
    for action in actions:
        view.add_item(_ReplyButton(action))
    if persistent or undo:
        view.add_item(_UndoButton(None if persistent else undo))
    return view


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
        if isinstance(result, MarketReceipt):
            if action == "refresh":
                await _share_refresh(bot, interaction, message, result)
            else:
                await send_private_report(interaction, result)
            return
    except Exception:
        LOGGER.exception("Reply action %s failed for message %s", action, message.id)
        result = "I couldn't finish that follow-up. Please try again."
    await send_interaction_reply_chunks(interaction, result, ephemeral=True)


async def _share_refresh(bot, interaction, message, receipt: MarketReceipt) -> None:
    metrics: dict[str, int | str] = {
        RECEIPTS_KEY: serialize_receipts((receipt,)), "agent_final_status": "success",
        "agent_successful_tool_sequence": "market_report",
    }
    # A fresh public message gets its own receipt, never the previous member's request or diagnostics.
    snapshot = ResponseDiagnosticSnapshot(
        captured_at=datetime.now(timezone.utc), guild_id=interaction.guild_id, channel_id=interaction.channel_id,
        source_message_id=interaction.id, source_message_url=message.jump_url, source_user_id=interaction.user.id,
        prompt="Refresh", context_lines=(), image_context_lines=(), reply_text=receipt.text, metrics=metrics,
    )
    delivery = await send_message_reply_chunks(
        bot, message, "", receipts=(receipt,), view=reply_view(snapshot_actions(snapshot)),
    )
    if delivery.complete:
        await bot.diagnostics.remember(snapshot, [sent.id for sent in delivery.messages])


async def _dispatch(bot, interaction, action: str) -> str | MarketReceipt:
    snapshot = await bot.diagnostics.lookup(
        guild_id=interaction.guild_id, channel_id=interaction.channel_id, reference_message_id=interaction.message.id,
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
    cooldown = (*key, interaction.message.id if action in _BASKET_ACTIONS else 0,
                action if action in _MARKET_ACTIONS else "model")
    now = time.monotonic()
    if bot._reply_cooldowns.get(cooldown, 0) > now:
        return "Give it a few seconds before trying again."
    bot._reply_cooldowns = {k: expiry for k, expiry in bot._reply_cooldowns.items() if expiry > now}
    bot._reply_cooldowns[cooldown] = now + 10
    try:
        result = await bot._active_requests.run(key, _follow_up(bot, interaction, snapshot, action, actions[action]))
        if result is None:
            bot._reply_cooldowns.pop(cooldown, None)
            if action == "my_stocks":
                return "I couldn't get fresh prices for your watchlist."
            if action == "refresh":
                return "No prices were available for that basket and session."
            return f"{LABELS[action]} needs more price history than I could retrieve for this basket."
        return result
    except RequestCancelled:
        return "Cancelled."


async def _follow_up(bot, interaction, snapshot, action: str, arguments: str) -> str | MarketReceipt | None:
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
        receipt = outcome.result.receipt
        if action == "my_stocks" and outcome.result.status == ToolStatus.EMPTY:
            return "Your watchlist is empty or disabled. Enable memory and save some tickers first."
        if outcome.result.status != ToolStatus.OK or not isinstance(receipt, MarketReceipt):
            LOGGER.warning("Market follow-up unavailable action=%s status=%s latency_ms=%s",
                           action, outcome.result.status, outcome.latency_ms)
            return None
        if action == "refresh":
            previous, = _reports(snapshot.metrics) or [{}]
            return receipt.compared_to(previous)
        return receipt

    prompt = snapshot.prompt
    context, images, labels = [], [], []
    tools = _READS
    if action == "retry" or (action == "research" and user.id == snapshot.source_user_id):
        # Never silently retry a superseded prompt or resurrect a deleted correction.
        ids = str(snapshot.metrics.get("_request_update_ids", "")).split(",")
        for update_id in filter(None, ids[:MAX_UPDATES]):
            try:
                correction = await interaction.channel.fetch_message(int(update_id))
            except (discord.NotFound, discord.Forbidden, ValueError):
                return "I can't read the complete request anymore. Please ask again in chat."
            if correction.author.id != snapshot.source_user_id or correction.edited_at:
                return "That request changed. Please ask again in chat."
            prompt += "\nRequester update: " + clean_trigger_content(correction, bot_user_id=bot.user.id)
    if action == "retry":
        # Rebuild linked context under today's permissions, never replay a diagnostic dump.
        try:
            original = await interaction.channel.fetch_message(snapshot.source_message_id)
        except (discord.NotFound, discord.Forbidden):
            return "I can't read the original request anymore."
        if original.author.id != snapshot.source_user_id or original.edited_at:
            return "That request changed. Please ask again in chat."
        assembled = await bot._message_context_collector.collect(original, requester=user)
        context, images, labels = assembled.lines, assembled.image_urls, assembled.image_lines
    elif action in {"summary", "expand"}:
        prompt = ("Summarize your previous answer in one or two sentences. Keep its caveats." if action == "summary"
                  else "Explain your previous answer a little further. Unpack the reasoning in a few sentences "
                       "without adding unverified facts. Keep its caveats.")
        context = ["Nycti: " + snapshot.reply_text[:6000]]
        tools = frozenset()
    elif action == "why":
        prompt = ("What explains these moves in the displayed report? Check news from that session. "
                  "Give one short line per ticker; if no catalyst is verified, say so. Don't guess.")
        context = ["Displayed market moves:\n" + arguments]
        tools = frozenset({"quote", "web", "url_extract"}) & _READS
    elif action == "research":
        # Other members can expand the answer without recovering the original prompt.
        question = "\nOriginal question: " + prompt if user.id == snapshot.source_user_id else ""
        prompt = "Research your previous answer further. Verify the key claims and add new findings." + question
        context = ["Nycti: " + snapshot.reply_text[:3000]]
    answer = await bot.agent.respond(AgentRequest(
        **scope, user_name=user.display_name, user_global_name=user.global_name or user.name,
        prompt=prompt, context_lines=context, include_memories=False,
        image_attachment_urls=images, image_context_lines=labels,
        depth_override={"research": "deep", "why": "quick"}.get(action), tool_allowlist=tools,
    ))
    if action == "why" and not answer.sources:
        return "I couldn't verify a catalyst for the displayed moves."
    return bot._render_discord_emojis(answer.text, interaction.guild)
