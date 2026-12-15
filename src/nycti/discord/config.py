from __future__ import annotations

from typing import Any

import discord
from discord import app_commands

from nycti.discord.common import require_guild_manager
from nycti.discord.core import in_transaction, require_user, respond
from nycti.timezones import canonicalize_timezone_name


def register_config_commands(bot: Any, *, guild: Any = None) -> None:
    config_group = app_commands.Group(name="config", description="Configure your bot settings")

    @config_group.command(name="time", description="Set your timezone for reminders and date context.")
    @app_commands.describe(timezone="Timezone like PST or America/Los_Angeles")
    async def config_time(interaction: discord.Interaction, timezone: str) -> None:
        if not await require_user(interaction):
            return
        canonical = canonicalize_timezone_name(timezone)
        if canonical is None:
            await respond(interaction, "Unknown timezone. Use something like `PST`, `UTC`, or `America/Los_Angeles`.")
            return
        stored = await in_transaction(
            bot, lambda session: bot.services.memory.set_timezone_name(session, interaction.user.id, canonical)
        )
        await respond(interaction, f"Timezone set to `{stored}` for your reminders and date context.")

    @config_group.command(name="changelog", description="Set or clear the startup changelog channel for this server.")
    @app_commands.guild_only()
    @app_commands.describe(channel="Target channel; leave empty to clear the server changelog channel")
    async def config_changelog(interaction: discord.Interaction, channel: discord.TextChannel | None = None) -> None:
        if not await require_guild_manager(interaction, "configure the changelog channel"):
            return
        await in_transaction(bot, lambda session: bot._changelog_service.set_channel_id(
            session, guild_id=interaction.guild.id, channel_id=channel.id if channel is not None else None,
        ))
        await respond(
            interaction,
            "Startup changelog channel cleared for this server."
            if channel is None
            else f"Startup changelog channel set to {channel.mention}.",
        )

    bot.tree.add_command(config_group, guild=guild)
