from __future__ import annotations

from typing import Any

import discord
from discord import app_commands

from nycti.discord.common import respond


def format_help_message(page: int = 1) -> str:
    pages = {
        1: (
            "**Nycti Help 1/2**\n"
            "Triggers:\n"
            "- mention the bot or reply to a bot message (default)\n"
            "- a leading configured name may also be enabled\n\n"
            "Core commands:\n"
            "- `/help page:<1-2>`: show a help page\n"
            "- `/ping`: verify the bot is online\n"
            "- `/show debug:<true|false> [memory:<true|false>] [thinking:<true|false>]`: toggle reply overlays\n"
            "- `/depth [mode:<quick|grounded|deep|auto>]`: set answer depth or show your runtime preferences\n"
            "- `/benchmark suite|failures|trace`: run manifest-based real-LLM evals or inspect saved failures (`Manage Server`)\n"
            "- `/cancel`: cancel your active prompt in this channel\n"
            "- `/confirm proposal:<id>`: confirm one exact pending action\n"
            "- `/alerts`: watches here; cancel a market alert with `cancel` or a page watch with `cancel_page`\n"
            "- `/leaderboard`: this channel's prediction scores\n"
            "- `/cancel_all`: cancel all in-flight prompts (`Manage Server` required)\n"
            "- `/reset`: clear runtime state and active prompts (`Manage Server` required)\n"
            "- `/logs [period:<day|week|custom>] [hours]`: show server usage logs (`Manage Server` required)\n"
            "- `/memories [userid:<id>]`: list your stored memories, or another user's if you're the configured admin\n"
            "- `/memory enable:<true|false>`: enable or disable memory\n"
            "- `/memory forget:<id> [userid:<id>]`: delete one memory by ID; `userid` is admin-only\n"
            "- `/memory profile:<true> [userid:<id>]`: view the compact profile note; `userid` is admin-only\n"
            "- With memory on, ask to add, replace or remove a phrase in your profile in chat.\n"
            "- `/memory profile_text:<note>`: privately replace your profile note\n"
            "- `/memory clear_profile:<true> [userid:<id>]`: clear the compact profile note; `userid` is admin-only\n"
            "- ask naturally in chat for reminders\n"
            "- `/reminders`, `/reminders_all`, `/forget_reminder`\n"
            "- `/config time timezone:<zone>`: set your timezone\n\n"
            "Next:\n"
            "- `/help page:2` for channels, changelog, and tips"
        ),
        2: (
            "**Nycti Help 2/2**\n"
            "Channels / changelog:\n"
            "- `/config changelog channel:<channel>`: set or clear the startup changelog channel (`Manage Server` required)\n"
            "- `/channel set alias:<name> channel_id:<id>`: create or update a channel alias (`Manage Server` required)\n"
            "- `/channel delete alias:<name>`: remove an alias (`Manage Server` required)\n"
            "- `/channel list`: show configured aliases\n"
            "- `/nickname action:<add|delete|list> [user:<member>] [alias:<name-or-id>] [note:<text>]`: manage member aliases (`Manage Server` required for add/delete)\n"
            "- `/emoji`: list/info, alias overrides, manual import (`/confirm`), pin/block controls, meaning overrides, and backfill\n"
            "- `/test changelog`: post the current changelog message to the configured changelog channel (`Manage Server` required)\n\n"
            "Tips:\n"
            "- ask for an earnings card, relative returns vs SPY/QQQ/SOXX, a price alert or a dated prediction\n"
            "- Refresh updates this chart publicly. My Stocks shows your own watchlist privately. Why? and Expand are private.\n"
            "- with memory on, tell Nycti how short, playful or technical you prefer replies\n"
            "- ask naturally for current or verified information; Nycti chooses the grounding tool\n"
            "- reply `bad bot` directly to a recent response, or naturally tell Nycti what it got wrong, to log it for review\n"
            "- admins can mention the bot with `plsfix` to post a recent diagnostics bundle to the debug channel\n"
            "- Mention Nycti again while it works to adjust a request. Undo your chat settings edits within two minutes.\n"
            "- Ask to learn a reusable format (memory on), or watch a public page for an event. Review with `/confirm`.\n"
            "- the bot only posts in other channels when you explicitly ask it to and it has permission there\n"
            "- reminders and date parsing use your configured timezone\n"
            "- answer depth and debug/memory/thinking toggles are per-user and reset on bot restart\n\n"
            "Next:\n"
            "- `/help page:1` for core commands, memory, and reminders"
        ),
    }
    return pages.get(page, "Use `/help page:1` or `/help page:2`.")


def register_help_command(bot: Any, *, guild: Any = None) -> None:
    @bot.tree.command(name="help", description="Show commands and usage tips.", guild=guild)
    @app_commands.describe(page="Help page number: 1 or 2")
    async def help_command(interaction: discord.Interaction, page: int = 1) -> None:
        await respond(interaction, format_help_message(page))
