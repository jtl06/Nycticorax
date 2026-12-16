"""Runtime preferences, cancellation and benchmark commands."""

from __future__ import annotations

from typing import Any

import discord
from discord import app_commands

from nycti.chat.contracts import AnswerProfile
from nycti.discord.common import SERVER_ONLY_MESSAGE, require_guild, require_user, respond
from nycti.discord.live_benchmarks import register_live_benchmark_commands
from nycti.formatting import format_ping_message
from nycti.prompts import get_system_prompt


def _overlays(bot: Any) -> tuple[tuple[str, set[int]], ...]:
    """Reply labels and user sets in /show option order."""
    return (
        ("Latency debug", bot._latency_debug_enabled_users),
        ("Memory debug", bot._memory_debug_enabled_users),
        ("Reasoning summary", bot._thinking_enabled_users),
    )


def set_user_depth_preference(bot: Any, *, user_id: int, mode: str) -> AnswerProfile | None:
    normalized = mode.strip().casefold()
    if normalized == "auto":
        bot._depth_preferences.pop(user_id, None)
        return None
    profile = AnswerProfile(normalized)
    bot._depth_preferences[user_id] = profile
    return profile


def format_runtime_preference_status(bot: Any, *, user_id: int) -> str:
    depth = bot._depth_preferences.get(user_id) or "auto"
    overlays = "; ".join(
        f"{label.lower()}: `{'on' if user_id in members else 'off'}`"
        for label, members in _overlays(bot)
    )
    return (
        f"Runtime preferences — answer depth: `{depth}`; "
        f"{overlays}. These preferences reset on bot restart."
    )


def register_core_commands(bot: Any, *, guild: Any = None) -> None:
    command = bot.tree.command

    @command(name="ping", description="Check whether the bot is online.", guild=guild)
    async def ping(interaction: discord.Interaction) -> None:
        await respond(interaction, format_ping_message(bot.latency))

    @command(name="show", description="Toggle reply overlays for your replies.", guild=guild)
    @app_commands.describe(
        debug="true to include timing diagnostics, false to disable them",
        memory="true to include memory retrieval diagnostics, false to disable them",
        thinking="true to allow reasoning summary, false to hide it",
    )
    async def show(
        interaction: discord.Interaction,
        debug: bool | None = None,
        memory: bool | None = None,
        thinking: bool | None = None,
    ) -> None:
        if not await require_user(interaction):
            return
        user_id = interaction.user.id
        messages: list[str] = []
        for (label, members), enabled in zip(_overlays(bot), (debug, memory, thinking), strict=True):
            if enabled is None:
                continue
            (members.add if enabled else members.discard)(user_id)
            messages.append(f"{label} {'enabled' if enabled else 'disabled'}.")
        if messages:
            messages.append("These toggles reset on bot restart.")
            await respond(interaction, " ".join(messages))
        else:
            await respond(interaction, format_runtime_preference_status(bot, user_id=user_id))

    @command(name="depth", description="Set answer depth for your future requests.", guild=guild)
    @app_commands.describe(mode="Choose quick, grounded, deep, or automatic routing")
    @app_commands.choices(mode=[
        app_commands.Choice(name="Automatic", value="auto"),
        *(app_commands.Choice(name=profile.value.title(), value=profile.value) for profile in AnswerProfile),
    ])
    async def depth(interaction: discord.Interaction, mode: str | None = None) -> None:
        if not await require_user(interaction):
            return
        if mode is None:
            await respond(interaction, format_runtime_preference_status(bot, user_id=interaction.user.id))
            return
        try:
            profile = set_user_depth_preference(bot, user_id=interaction.user.id, mode=mode)
        except ValueError:
            message = "Choose `quick`, `grounded`, `deep`, or `auto`."
        else:
            message = (
                "Answer depth set to `auto`; Nycti will use the standard grounded budget."
                if profile is None
                else f"Answer depth set to `{profile}` for your future requests. "
                "Use `/depth mode:auto` to restore automatic routing."
            )
        await respond(interaction, message)

    @command(name="cancel", description="Cancel your active prompt in this channel.", guild=guild)
    async def cancel(interaction: discord.Interaction) -> None:
        channel_id = getattr(interaction.channel, "id", None)
        if channel_id is None or interaction.user is None:
            await respond(interaction, SERVER_ONLY_MESSAGE)
            return
        cancelled = bot._active_requests.cancel((channel_id, interaction.user.id))
        await respond(
            interaction,
            "Cancelling your active request." if cancelled else "You do not have an active request in this channel.",
        )

    @command(name="cancel_all", description="Cancel all active in-flight prompts.", guild=guild)
    @app_commands.guild_only()
    async def cancel_all(interaction: discord.Interaction) -> None:
        if await require_guild(interaction, manage="cancel all active prompts") is None:
            return
        count = bot._active_requests.cancel_all()
        await respond(interaction, f"Cancelling `{count}` active prompt(s)." if count else "No active prompts to cancel.")

    @command(name="reset", description="Hard reset runtime state for the bot.", guild=guild)
    @app_commands.guild_only()
    async def reset(interaction: discord.Interaction) -> None:
        if await require_guild(interaction, manage="reset bot runtime state") is None:
            return
        count = bot._active_requests.cancel_all()
        for _, members in _overlays(bot):
            members.clear()
        bot._depth_preferences.clear()
        get_system_prompt.cache_clear()
        await respond(
            interaction,
            f"Runtime reset complete. Cancelled `{count}` active prompt(s), cleared per-user preferences, "
            "and refreshed the cached system prompt for the next request.",
        )

    benchmark_group = app_commands.Group(name="benchmark", description="Run benchmark tasks")
    register_live_benchmark_commands(bot, benchmark_group)
    bot.tree.add_command(benchmark_group, guild=guild)
