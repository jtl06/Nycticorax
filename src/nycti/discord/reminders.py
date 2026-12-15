from __future__ import annotations

from typing import Any

import discord
from discord import app_commands

from nycti.discord.common import require_guild_manager
from nycti.discord.core import in_transaction, require_user, respond
from nycti.formatting import format_reminder_list


def register_reminder_commands(bot: Any, *, guild: Any = None) -> None:
    async def show_pending(interaction: discord.Interaction, *, server: bool) -> None:
        async with bot.database.session() as session:
            zone = await bot.services.memory.get_timezone_name(session, interaction.user.id)
            if server:
                rows = await bot.services.reminders.list_pending_for_guild(session, guild_id=interaction.guild.id)
                empty = "There are no pending reminders in this server."
            else:
                rows = await bot.services.reminders.list_pending_for_user(session, user_id=interaction.user.id)
                empty = "You have no pending reminders."
        await respond(interaction, format_reminder_list(rows, timezone_name=zone, include_owner=server) if rows else empty)

    @bot.tree.command(name="reminders", description="Show your pending reminders.", guild=guild)
    async def reminders(interaction: discord.Interaction) -> None:
        if await require_user(interaction):
            await show_pending(interaction, server=False)

    @bot.tree.command(name="reminders_all", description="Show all pending reminders in this server.", guild=guild)
    @app_commands.guild_only()
    async def reminders_all(interaction: discord.Interaction) -> None:
        if await require_guild_manager(interaction, "view all pending reminders"):
            await show_pending(interaction, server=True)

    @bot.tree.command(name="forget_reminder", description="Delete one of your pending reminders by ID.", guild=guild)
    @app_commands.describe(reminder_id="The reminder ID shown by /reminders.")
    async def forget_reminder(interaction: discord.Interaction, reminder_id: int) -> None:
        if not await require_user(interaction):
            return
        deleted = await in_transaction(bot, lambda session: bot.services.reminders.delete_reminder(
            session, user_id=interaction.user.id, reminder_id=reminder_id,
        ))
        await respond(interaction, "Reminder deleted." if deleted else "No pending reminder found for that ID.")
