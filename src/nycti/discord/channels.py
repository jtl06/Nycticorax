from __future__ import annotations

from typing import Any

import discord
from discord import app_commands

from nycti.channel_aliases import normalize_channel_alias
from nycti.discord.common import require_guild_manager
from nycti.discord.core import in_transaction, read_session, require_user, respond
from nycti.formatting import format_channel_alias_list

_MANAGE = "manage channel aliases"


def register_channel_commands(bot: Any, *, guild: Any = None) -> None:
    channel_group = app_commands.Group(name="channel", description="Manage cross-channel aliases")
    app_commands.guild_only(channel_group)
    aliases = bot.channel_alias_service

    @channel_group.command(name="set", description="Set or update a channel alias.")
    @app_commands.describe(alias="Short alias like alerts", channel_id="Target Discord channel ID")
    async def channel_set(interaction: discord.Interaction, alias: str, channel_id: str) -> None:
        if not await require_guild_manager(interaction, _MANAGE):
            return
        normalized = normalize_channel_alias(alias)
        if normalized is None or not channel_id.isdigit():
            await respond(interaction, "Alias must use letters, numbers, `-`, or `_`, and channel_id must be numeric.")
            return
        row = await in_transaction(bot, lambda session: aliases.set_alias(
            session, guild_id=interaction.guild.id, alias=normalized, channel_id=int(channel_id),
        ))
        await respond(interaction, f"Alias `{row.alias}` now points to <#{row.channel_id}>.")

    @channel_group.command(name="delete", description="Delete a channel alias.")
    @app_commands.describe(alias="Alias to remove")
    async def channel_delete(interaction: discord.Interaction, alias: str) -> None:
        if not await require_guild_manager(interaction, _MANAGE):
            return
        deleted = await in_transaction(
            bot, lambda session: aliases.delete_alias(session, guild_id=interaction.guild.id, alias=alias)
        )
        await respond(interaction, "Channel alias deleted." if deleted else "No channel alias found for that name.")

    @channel_group.command(name="list", description="List configured channel aliases.")
    async def channel_list(interaction: discord.Interaction) -> None:
        if not await require_user(interaction, in_guild=True):
            return
        rows = await read_session(bot, lambda session: aliases.list_aliases(session, guild_id=interaction.guild.id))
        await respond(interaction, format_channel_alias_list(rows))

    bot.tree.add_command(channel_group, guild=guild)
