from __future__ import annotations

import logging
from typing import Any

import discord
from discord import app_commands

from nycti.chat.action_confirmation import ActionKind, EmojiImportAction, render_action_proposal_card
from nycti.discord.common import can_manage_guild, is_configured_guild
from nycti.discord.emoji_import import can_create_emoji
from nycti.emoji_catalog import emoji_flags, emoji_name, use_count

LOGGER = logging.getLogger(__name__)
EMOJI_ACTIONS = ("list", "info", "override", "delete", "import", "pin", "unpin",
                 "block", "unblock", "meaning", "forget_meaning", "backfill")
_CONTROL_ACTIONS = frozenset({"pin", "unpin", "block", "unblock", "forget_meaning", "meaning"})
_MANAGE_SERVER_ACTIONS = {
    "backfill": "backfill emoji usage",
    **dict.fromkeys(_CONTROL_ACTIONS, "change emoji learning controls"),
    "override": "change emoji overrides",
    "delete": "change emoji overrides",
}


async def manage_emoji(
    bot: Any, interaction: Any, *, action: str, emoji: str = "", alias: str = "", page: int = 1,
    meaning: str = "",
) -> str:
    guild = interaction.guild
    if guild is None or not is_configured_guild(
        guild_id=guild.id, configured_guild_id=bot.settings.discord_guild_id,
    ):
        return "Use this command in Nycti's configured server."
    catalog = bot.emoji_catalog
    if action in _MANAGE_SERVER_ACTIONS and not can_manage_guild(interaction.user):
        return f"You need Manage Server permission to {_MANAGE_SERVER_ACTIONS[action]}."
    if action == "backfill":
        return await bot._emoji_backfill.run(guild, force=True)
    if action == "list":
        return await catalog.listing(guild, page)
    if action == "info":
        resolved = await catalog.resolve(guild, emoji)
        state = await catalog.learning_state(guild.id)
        source = str(catalog.source_id(guild.id, resolved.id))
        entry = state.get("meanings", {}).get(source, {})
        status = "explicit override" if entry.get("manual") else "tentative inference"
        return (f"Emoji: {resolved.name} (ID {resolved.id})\n"
                f"Eligible uses: {use_count(state.get('usage', {}).get(source, {}))} (2 needed for import)\n"
                f"Image safety: {state.get('image_safety', {}).get(source, {}).get('approved', 'not assessed')}\n"
                f"Meaning ({status}): {entry.get('meaning', 'unknown')}\n"
                f"Managed slot: {state.get('managed', {}).get(source, 'not auto-imported')}\n"
                f"Controls: {emoji_flags(state, source)}")
    if action in _CONTROL_ACTIONS:
        resolved = await catalog.resolve(guild, emoji)
        if action == "meaning":
            return await bot._emoji_learner.set_meaning(guild, resolved, meaning)
        await catalog.control(guild.id, resolved.id, action)
        return f"Emoji control applied: {action}. No server emoji was deleted."
    if action == "delete":
        await catalog.override(guild.id, alias, None)
        return "Emoji override removed. The server emoji itself was not deleted."
    if action == "override":
        resolved = await catalog.resolve(guild, emoji)
        await catalog.observe(guild.id, resolved.token)
        await catalog.override(guild.id, alias, resolved)
        available = catalog.replacements(guild).get(emoji_name(alias).casefold())
        return (f":{emoji_name(alias)}: now maps to {available}." if available else
                "Override saved. Import that external emoji before Nycti can render it.")
    if action == "import":
        if not can_create_emoji(interaction.user) or not can_create_emoji(guild.me):
            return "Emoji imports need Create Expressions or Manage Expressions for both you and Nycti."
        resolved = await catalog.resolve(guild, emoji)
        name = emoji_name(alias or resolved.name)
        await catalog.observe(guild.id, resolved.token)
        proposal = await bot.services.actions.action_confirmations.propose(
            kind=ActionKind.IMPORT_EMOJI,
            payload=EmojiImportAction(resolved.id, name, resolved.animated),
            guild_id=guild.id, request_channel_id=interaction.channel_id,
            user_id=interaction.user.id, source_message_id=None,
        )
        return render_action_proposal_card(proposal)
    return "Unknown emoji action. Choose one of the listed actions."


def register_emoji_commands(bot: Any, *, guild: Any = None) -> None:
    @bot.tree.command(name="emoji", description="View learned emojis, override aliases, or propose an import.", guild=guild)
    @app_commands.guild_only()
    @app_commands.choices(action=[app_commands.Choice(name=name, value=name) for name in EMOJI_ACTIONS])
    @app_commands.describe(
        emoji="Paste a custom emoji, learned name, or ID",
        alias="Alias to override/delete, or optional name for an import",
        page="Catalog page (12 entries per page)",
        meaning="Short generic usage meaning for action:meaning (Manage Server required)",
    )
    async def emoji_command(
        interaction: discord.Interaction, action: str, emoji: str = "", alias: str = "", page: int = 1,
        meaning: str = "",
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            result = await manage_emoji(bot, interaction, action=action, emoji=emoji, alias=alias, page=page, meaning=meaning)
        except ValueError as exc:
            result = str(exc)
        except Exception:
            LOGGER.exception("Emoji catalog command failed.")
            result = "Couldn't update the emoji catalog. Please try again."
        await interaction.followup.send(result, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
