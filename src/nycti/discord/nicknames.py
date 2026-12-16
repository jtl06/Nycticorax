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
        await respond(interaction, await _nickname_reply(bot, guild.id, interaction.user.id, action, user, alias, note))


async def _nickname_reply(
    bot: Any,
    guild_id: int,
    requester_id: int,
    action: str,
    user: discord.Member | None,
    alias: str | None,
    note: str,
) -> str:
    service = bot.services.members
    if action == "list":
        rows = await read_session(bot, lambda session: service.list_aliases(session, guild_id=guild_id))
        return format_member_alias_list(rows)
    has_alias = bool(alias and alias.strip())
    if action == "add":
        if user is None or not has_alias:
            return "For `action=add`, both `user` and `alias` are required."
        try:
            row = await in_transaction(bot, lambda session: service.set_alias(
                session, guild_id=guild_id, user_id=user.id, alias=alias, note=note,
                created_by_id=requester_id,
            ))
        except ValueError as exc:
            return str(exc)
        return f"Alias `{row.alias}` now points to {user.mention}."
    if action == "delete":
        if not has_alias:
            return "For `action=delete`, `alias` is required."
        deleted = await in_transaction(
            bot, lambda session: service.delete_alias(session, guild_id=guild_id, alias=alias)
        )
        return "Member alias deleted." if deleted else "No member alias found for that alias or ID."
    return "Unknown action. Use add, delete, or list."
