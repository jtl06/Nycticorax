from __future__ import annotations

from typing import Any

import discord
from discord import app_commands

from nycti.discord.common import in_transaction, read_session, require_guild, respond
from nycti.member_aliases import format_member_alias_list


def register_nickname_commands(bot: Any, *, guild: Any = None) -> None:
    @bot.tree.command(name="nickname", description="Manage member nicknames and aliases.", guild=guild)
    @app_commands.guild_only()
    @app_commands.describe(
        action="add, delete, or list",
        user="Required for add: Discord member this alias refers to",
        alias="Required for add/delete: nickname shorthand or alias ID",
        note="Optional short context blurb for add",
    )
    @app_commands.choices(
        action=[app_commands.Choice(name=name, value=name) for name in ("add", "delete", "list")],
    )
    async def nickname_command(
        interaction: discord.Interaction,
        action: str,
        user: discord.Member | None = None,
        alias: str | None = None,
        note: str = "",
    ) -> None:
        guild = await require_guild(interaction, manage=None if action == "list" else "manage member aliases")
        if guild is None:
            return
        service = bot.services.members
        if action == "list":
            rows = await read_session(bot, service.list_aliases, guild_id=guild.id)
            message = format_member_alias_list(rows)
        elif action == "add":
            if user is None or not alias or not alias.strip():
                await respond(interaction, "For `action=add`, both `user` and `alias` are required.")
                return
            try:
                row = await in_transaction(
                    bot, service.set_alias, guild_id=guild.id, user_id=user.id, alias=alias,
                    note=note, created_by_id=interaction.user.id,
                )
            except ValueError as exc:
                message = str(exc)
            else:
                message = f"Alias `{row.alias}` now points to {user.mention}."
        elif action == "delete":
            if not alias or not alias.strip():
                await respond(interaction, "For `action=delete`, `alias` is required.")
                return
            deleted = await in_transaction(bot, service.delete_alias, guild_id=guild.id, alias=alias)
            message = "Member alias deleted." if deleted else "No member alias found for that alias or ID."
        else:
            message = "Unknown action. Use add, delete, or list."
        await respond(interaction, message)
