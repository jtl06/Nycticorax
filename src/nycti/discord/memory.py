from __future__ import annotations

from typing import Any

import discord
from discord import app_commands

from nycti.discord.common import in_transaction, read_session, require_user, respond
from nycti.permissions import can_manage_user_memories, can_view_user_memories

_MEMORY_USAGE = (
    "Use `/memory enable:<true|false>`, `/memory forget:<id>`, "
    "`/memory profile:<true>`, `/memory profile_text:<note>`, `/memory clear_profile:<true>`, or "
    "`/memory memory_id:<id> visibility:<private|guild_shared|lore>`. "
)


async def _target_user(interaction: discord.Interaction, userid: str | None) -> int | None:
    if not await require_user(interaction):
        return None
    if userid is None:
        return interaction.user.id
    try:
        return int(userid.strip())
    except ValueError:
        await respond(interaction, "`userid` must be a Discord user ID.")
        return None


def register_memory_commands(bot: Any, *, guild: Any = None) -> None:
    def authorized(requester_id: int, target_user_id: int, *, view: bool) -> bool:
        check = can_view_user_memories if view else can_manage_user_memories
        return check(
            requester_id=requester_id, target_user_id=target_user_id,
            admin_user_id=bot.settings.discord_admin_user_id,
        )

    @bot.tree.command(name="memories", description="Show stored memories.", guild=guild)
    @app_commands.describe(userid="Optional user ID to inspect. Admin only for other users.")
    async def memories(interaction: discord.Interaction, userid: str | None = None) -> None:
        target_user_id = await _target_user(interaction, userid)
        if target_user_id is None:
            return
        if not authorized(interaction.user.id, target_user_id, view=True):
            await respond(
                interaction,
                "You can only view your own memories unless your user ID is configured as `DISCORD_ADMIN_USER_ID`.",
            )
            return
        service = bot.services.memory
        rows = await read_session(bot, service.list_memories, target_user_id, limit=10)
        await respond(interaction, service.format_memory_list(rows))

    @bot.tree.command(name="memory", description="Manage memory, profiles, and visibility.", guild=guild)
    @app_commands.describe(
        enable="true to enable memory, false to disable it",
        forget="The memory ID shown by /memories to delete",
        userid="Optional user ID for admin memory/profile actions",
        profile="true to view the compact personal profile note",
        clear_profile="true to clear the compact personal profile note",
        profile_text="Explicitly replace your profile note (memory must be enabled)",
        memory_id="Memory ID whose visibility should change",
        visibility="private, guild_shared, or lore",
    )
    async def memory(
        interaction: discord.Interaction,
        enable: bool | None = None,
        forget: int | None = None,
        userid: str | None = None,
        profile: bool | None = None,
        clear_profile: bool | None = None,
        profile_text: str | None = None,
        memory_id: int | None = None,
        visibility: str | None = None,
    ) -> None:
        target_user_id = await _target_user(interaction, userid)
        if target_user_id is None:
            return
        requester_id = interaction.user.id
        service = bot.services.memory
        # False counts as a selection. The two visibility fields form one action.
        change_visibility = memory_id is not None or visibility is not None
        actions = (enable, forget, profile, clear_profile, profile_text)
        selected = sum(value is not None for value in actions) + int(change_visibility)
        if selected > 1:
            message = "Use only one memory action at a time."
        elif profile is False or clear_profile is False:
            message = "Use `true` for profile view/clear actions; `false` does not change memory settings."
        elif change_visibility:
            message = await _visibility_reply(bot, interaction, target_user_id, memory_id, visibility)
        elif selected and not authorized(requester_id, target_user_id, view=bool(profile)):
            message = "You can only manage your own memory unless your user ID is configured as `DISCORD_ADMIN_USER_ID`."
        elif enable is not None:
            if target_user_id != requester_id:
                message = "`enable` can only be changed for yourself."
            else:
                await in_transaction(bot, service.set_enabled, requester_id, enable)
                message = ("Memory enabled for your future chats." if enable else
                           "Memory disabled. Existing memories are kept until you delete them.")
        elif profile:
            note = await read_session(bot, service.get_personal_profile_md, target_user_id)
            message = note or "No compact profile note stored yet."
        elif profile_text is not None:
            if not profile_text.strip() or len(profile_text) > 1600:
                message = "Profile text must contain 1-1600 characters."
            else:
                updated = await in_transaction(
                    bot, service.apply_personal_profile_update, user_id=target_user_id, profile_md=profile_text,
                )
                message = "Profile updated." if updated else "Enable memory first and use a non-sensitive profile note."
        elif forget is not None:
            deleted = await in_transaction(bot, service.delete_memory, target_user_id, forget)
            message = "Memory deleted." if deleted else "No memory found for that ID."
        elif clear_profile:
            cleared = await in_transaction(bot, service.clear_personal_profile, target_user_id)
            message = "Compact profile cleared." if cleared else "No compact profile note was stored."
        else:
            message = _MEMORY_USAGE
        await respond(interaction, message)


async def _visibility_reply(
    bot: Any, interaction: discord.Interaction, target_user_id: int, memory_id: int | None, visibility: str | None,
) -> str:
    if memory_id is None or visibility is None:
        return "Changing visibility requires both `memory_id` and `visibility`."
    if target_user_id != interaction.user.id:
        return "Only a memory's owner can change its visibility."
    try:
        updated = await in_transaction(
            bot, bot.services.memory.set_memory_visibility, requester_user_id=interaction.user.id,
            memory_id=memory_id, visibility=visibility, guild_id=interaction.guild_id,
        )
    except ValueError as exc:
        return str(exc)
    if updated is None:
        return "No owned memory in this server was found for that ID."
    return f"Memory `{updated.id}` visibility is now `{updated.visibility}`."
