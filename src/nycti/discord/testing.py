from __future__ import annotations

from typing import Any

import discord
from discord import app_commands

from nycti.changelog import build_changelog_announcement
from nycti.discord.common import require_guild, respond


def register_testing_commands(bot: Any, *, guild: Any = None) -> None:
    test_group = app_commands.Group(name="test", description="Run test utilities")
    app_commands.guild_only(test_group)

    @test_group.command(name="changelog", description="Post the current changelog message to the changelog channel.")
    async def test_changelog(interaction: discord.Interaction) -> None:
        guild = await require_guild(interaction, manage="test changelog posting")
        if guild is None:
            return
        await respond(interaction, await _changelog_test_reply(bot, guild.id))

    bot.tree.add_command(test_group, guild=guild)


async def _changelog_test_reply(bot: Any, guild_id: int) -> str:
    service = bot._changelog_service
    async with bot.database.session() as session:
        channel_id = await service.get_channel_id(session, guild_id=guild_id)
        previous_snapshot = await service.get_last_snapshot(session, guild_id=guild_id)
    announcement = build_changelog_announcement(bot.settings, previous_snapshot=previous_snapshot)
    if announcement is None:
        return (
            "No new changelog lines are pending. Update `src/nycti/changelog.md`, "
            "or ensure `.git` is available for commit-message fallback."
        )
    if channel_id is None:
        return "No changelog channel is configured for this server. Use `/config changelog` first."
    if not await service.post_announcement(channel_id, announcement.content):
        return "Failed to post the changelog test message."
    return f"Posted changelog test message to <#{channel_id}>."
