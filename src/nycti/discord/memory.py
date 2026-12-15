from __future__ import annotations

from typing import Any

import discord
from discord import app_commands

from nycti.permissions import can_manage_user_memories, can_view_user_memories


async def _target_user(interaction: discord.Interaction, userid: str | None) -> int | None:
    if interaction.user is None:
        return None
    if userid is None:
        return interaction.user.id
    try:
        return int(userid.strip())
    except ValueError:
        await interaction.response.send_message("`userid` must be a Discord user ID.", ephemeral=True)
        return None


def register_memory_commands(bot: Any, *, guild: Any = None) -> None:
    @bot.tree.command(name="memories", description="Show stored memories.", guild=guild)
    @app_commands.describe(userid="Optional user ID to inspect. Admin only for other users.")
    async def memories(interaction: discord.Interaction, userid: str | None = None) -> None:
        target_user_id = await _target_user(interaction, userid)
        if target_user_id is None:
            return
        if not can_view_user_memories(
            requester_id=interaction.user.id,
            target_user_id=target_user_id,
            admin_user_id=bot.settings.discord_admin_user_id,
        ):
            await interaction.response.send_message(
                "You can only view your own memories unless your user ID is configured as `DISCORD_ADMIN_USER_ID`.",
                ephemeral=True,
            )
            return
        async with bot.database.session() as session:
            memories_list = await bot.memory_service.list_memories(session, target_user_id, limit=10)
            message = bot.memory_service.format_memory_list(memories_list)
        await interaction.response.send_message(message, ephemeral=True)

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
        visibility_action = memory_id is not None or visibility is not None
        actions = (enable, forget, profile, clear_profile, profile_text)
        selected_actions = sum(action is not None for action in actions) + int(visibility_action)
        if not selected_actions:
            await interaction.response.send_message(
                "Use `/memory enable:<true|false>`, `/memory forget:<id>`, "
                "`/memory profile:<true>`, `/memory profile_text:<note>`, `/memory clear_profile:<true>`, or "
                "`/memory memory_id:<id> visibility:<private|guild_shared|lore>`. ",
                ephemeral=True,
            )
            return
        if selected_actions > 1:
            await interaction.response.send_message(
                "Use only one memory action at a time.",
                ephemeral=True,
            )
            return
        if profile is False or clear_profile is False:
            await interaction.response.send_message(
                "Use `true` for profile view/clear actions; `false` does not change memory settings.",
                ephemeral=True,
            )
            return
        if visibility_action:
            if memory_id is None or visibility is None:
                await interaction.response.send_message(
                    "Changing visibility requires both `memory_id` and `visibility`.",
                    ephemeral=True,
                )
                return
            if target_user_id != interaction.user.id:
                await interaction.response.send_message(
                    "Only a memory's owner can change its visibility.",
                    ephemeral=True,
                )
                return
            try:
                async with bot.database.session() as session:
                    updated = await bot.memory_service.set_memory_visibility(
                        session,
                        requester_user_id=interaction.user.id,
                        memory_id=memory_id,
                        visibility=visibility,
                        guild_id=interaction.guild_id,
                    )
                    await session.commit()
            except ValueError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return
            if updated is None:
                await interaction.response.send_message(
                    "No owned memory in this server was found for that ID.",
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(
                f"Memory `{updated.id}` visibility is now `{updated.visibility}`.",
                ephemeral=True,
            )
            return
        authorized = can_view_user_memories if profile else can_manage_user_memories
        if not authorized(
            requester_id=interaction.user.id,
            target_user_id=target_user_id,
            admin_user_id=bot.settings.discord_admin_user_id,
        ):
            await interaction.response.send_message(
                "You can only manage your own memory unless your user ID is configured as `DISCORD_ADMIN_USER_ID`.",
                ephemeral=True,
            )
            return
        if profile_text is not None and (not profile_text.strip() or len(profile_text) > 1600):
            await interaction.response.send_message("Profile text must contain 1-1600 characters.", ephemeral=True)
            return
        if enable is not None and target_user_id != interaction.user.id:
            await interaction.response.send_message("`enable` can only be changed for yourself.", ephemeral=True)
            return
        service = bot.memory_service
        async with bot.database.session() as session:
            if profile_text is not None:
                updated = await service.apply_personal_profile_update(
                    session, user_id=target_user_id, profile_md=profile_text,
                )
                message = "Profile updated." if updated else "Enable memory first and use a non-sensitive profile note."
            elif forget is not None:
                deleted = await service.delete_memory(session, target_user_id, forget)
                message = "Memory deleted." if deleted else "No memory found for that ID."
            elif profile:
                note = await service.get_personal_profile_md(session, target_user_id)
                message = note or "No compact profile note stored yet."
            elif clear_profile:
                cleared = await service.clear_personal_profile(session, target_user_id)
                message = "Compact profile cleared." if cleared else "No compact profile note was stored."
            else:
                await service.set_enabled(session, target_user_id, bool(enable))
                message = ("Memory enabled for your future chats." if enable else
                           "Memory disabled. Existing memories are kept until you delete them.")
            if not profile:
                await session.commit()
        await interaction.response.send_message(message, ephemeral=True)
