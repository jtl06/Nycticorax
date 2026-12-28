from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
from typing import Any

import discord
from discord import app_commands

from nycti.chat.action_confirmation import ActionConfirmationError
from nycti.discord.common import SERVER_ONLY_MESSAGE, respond
from nycti.market_watches import leaderboard, personal_watches
from nycti.page_watches import personal_pages
from nycti.discord.rate_limits import (
    DISCORD_OUTBOUND_CIRCUIT_BREAKER,
    try_discord_request,
)

LOGGER = logging.getLogger(__name__)
CONFIRMATION_TIMEOUT_MESSAGE = (
    "Confirmation timed out, so the action's final status is unknown. Check the target channel or "
    "your reminders, /alerts or server emojis before requesting another action."
)
CONFIRMATION_ERROR_MESSAGE = (
    "Nycti could not verify the confirmed action's final status. It may have completed; check the "
    "target channel, your reminders, /alerts or server emojis before retrying."
)


def normalize_proposal_id(value: str) -> str:
    normalized = value.strip().strip("`")
    if normalized.casefold().startswith("proposal:"):
        normalized = normalized.split(":", 1)[1].strip()
    return normalized


async def confirm_action_proposal(
    bot: Any,
    *,
    proposal_id: str,
    guild_id: int,
    channel_id: int,
    user_id: int,
) -> str:
    return await asyncio.wait_for(
        bot.services.actions.confirm_action(
            normalize_proposal_id(proposal_id),
            guild_id=guild_id,
            channel_id=channel_id,
            user_id=user_id,
        ),
        timeout=15.0,
    )


def format_confirmation_failure(exc: Exception) -> str:
    if isinstance(exc, ActionConfirmationError):
        return str(exc)
    if isinstance(exc, TimeoutError):
        return CONFIRMATION_TIMEOUT_MESSAGE
    return CONFIRMATION_ERROR_MESSAGE


def register_action_commands(bot: Any, *, guild: Any = None) -> None:
    @bot.tree.command(name="alerts", description="List your watches here or cancel a one-shot alert.", guild=guild)
    @app_commands.describe(cancel="Market alert number; confirmed predictions are locked",
                           cancel_page="Page watch number to cancel")
    async def alerts(interaction: discord.Interaction, cancel: app_commands.Range[int, 1] | None = None,
                     cancel_page: app_commands.Range[int, 1] | None = None) -> None:
        if interaction.guild_id is None or interaction.channel_id is None:
            await respond(interaction, SERVER_ONLY_MESSAGE)
            return
        if cancel and cancel_page:
            await respond(interaction, "Cancel one alert at a time.")
            return
        now = datetime.now(timezone.utc)
        scope = dict(guild_id=interaction.guild_id, channel_id=interaction.channel_id, user_id=interaction.user.id)
        pages = "" if cancel else await personal_pages(bot.database, **scope, cancel=cancel_page, now=now)
        markets = "" if cancel_page else await personal_watches(bot.database, **scope, cancel=cancel, now=now)
        await respond(interaction, "\n".join(filter(None, (markets, pages))) or "No active watches here.")

    @bot.tree.command(name="leaderboard", description="Show this channel's prediction standings.", guild=guild)
    async def standings(interaction: discord.Interaction) -> None:
        if interaction.guild_id is None or interaction.channel_id is None:
            await respond(interaction, SERVER_ONLY_MESSAGE)
            return
        result = await leaderboard(bot.database, guild_id=interaction.guild_id, channel_id=interaction.channel_id)
        await try_discord_request(lambda: interaction.response.send_message(
            result, allowed_mentions=discord.AllowedMentions.none()))

    @bot.tree.command(name="confirm", description="Confirm one exact Nycti action proposal.", guild=guild)
    @app_commands.describe(proposal="Proposal ID shown by Nycti, such as act_abc123")
    async def confirm(interaction: discord.Interaction, proposal: str) -> None:
        if interaction.guild_id is None or interaction.channel_id is None or interaction.user is None:
            await respond(interaction, SERVER_ONLY_MESSAGE)
            return
        deferred = await try_discord_request(
            lambda: interaction.response.defer(ephemeral=True),
            circuit_breaker=DISCORD_OUTBOUND_CIRCUIT_BREAKER,
        )
        if not deferred:
            return
        try:
            result = await confirm_action_proposal(
                bot, proposal_id=proposal, guild_id=interaction.guild_id,
                channel_id=interaction.channel_id, user_id=interaction.user.id,
            )
        except Exception as exc:
            result = format_confirmation_failure(exc)
            if not isinstance(exc, ActionConfirmationError):
                LOGGER.exception("Confirmed action did not return a definitive receipt.")
        await try_discord_request(
            lambda: interaction.followup.send(result, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()),
            circuit_breaker=DISCORD_OUTBOUND_CIRCUIT_BREAKER,
        )
