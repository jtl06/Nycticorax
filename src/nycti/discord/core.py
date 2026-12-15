"""Shared slash-command kit plus the core runtime-preference commands."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import discord
from discord import app_commands

from nycti.chat.run_state import AnswerProfile
from nycti.discord.common import SERVER_ONLY_MESSAGE, require_guild_manager
from nycti.discord.live_benchmarks import register_live_benchmark_commands
from nycti.discord.rate_limits import DISCORD_OUTBOUND_CIRCUIT_BREAKER, try_discord_request
from nycti.formatting import format_ping_message
from nycti.prompts import get_system_prompt

T = TypeVar("T")

DEPTH_CHOICES = (
    ("Automatic", "auto"),
    ("Quick", "quick"),
    ("Grounded", "grounded"),
    ("Deep", "deep"),
)
# (slash option, bot attribute holding enabled user IDs, status label, toggle label)
OVERLAY_TOGGLES = (
    ("debug", "_latency_debug_enabled_users", "latency debug", "Latency debug"),
    ("memory", "_memory_debug_enabled_users", "memory debug", "Memory debug"),
    ("thinking", "_thinking_enabled_users", "reasoning summary", "Reasoning summary"),
)


async def respond(interaction: discord.Interaction, content: str) -> bool:
    """Send one ephemeral command reply unless Discord's outbound cooldown is active."""
    return await try_discord_request(
        lambda: interaction.response.send_message(content, ephemeral=True),
        circuit_breaker=DISCORD_OUTBOUND_CIRCUIT_BREAKER,
    )


async def require_user(interaction: discord.Interaction, *, in_guild: bool = False) -> bool:
    if interaction.user is not None and (not in_guild or interaction.guild is not None):
        return True
    await respond(interaction, SERVER_ONLY_MESSAGE)
    return False


async def in_transaction(bot: Any, operation: Callable[[Any], Awaitable[T]]) -> T:
    """Run one command write in a short-lived session and commit it."""
    async with bot.database.session() as session:
        result = await operation(session)
        await session.commit()
    return result


async def read_session(bot: Any, operation: Callable[[Any], Awaitable[T]]) -> T:
    async with bot.database.session() as session:
        return await operation(session)


def set_user_depth_preference(bot: Any, *, user_id: int, mode: str) -> AnswerProfile | None:
    normalized = mode.strip().casefold()
    if normalized == "auto":
        bot._depth_preferences.pop(user_id, None)
        return None
    profile = AnswerProfile(normalized)
    bot._depth_preferences[user_id] = profile
    return profile


def format_runtime_preference_status(bot: Any, *, user_id: int) -> str:
    depth = bot._depth_preferences.get(user_id)
    overlays = "; ".join(
        f"{label}: `{'on' if user_id in getattr(bot, attr) else 'off'}`"
        for _option, attr, label, _toggle in OVERLAY_TOGGLES
    )
    return (
        f"Runtime preferences — answer depth: `{str(depth) if depth is not None else 'auto'}`; "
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
        choices = {"debug": debug, "memory": memory, "thinking": thinking}
        if all(value is None for value in choices.values()):
            await respond(interaction, format_runtime_preference_status(bot, user_id=interaction.user.id))
            return
        messages: list[str] = []
        for option, attr, _label, toggle in OVERLAY_TOGGLES:
            enabled = choices[option]
            if enabled is None:
                continue
            members: set[int] = getattr(bot, attr)
            (members.add if enabled else members.discard)(interaction.user.id)
            messages.append(f"{toggle} {'enabled' if enabled else 'disabled'}.")
        messages.append("These toggles reset on bot restart.")
        await respond(interaction, " ".join(messages))

    @command(name="depth", description="Set answer depth for your future requests.", guild=guild)
    @app_commands.describe(mode="Choose quick, grounded, deep, or automatic routing")
    @app_commands.choices(mode=[app_commands.Choice(name=name, value=value) for name, value in DEPTH_CHOICES])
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
        if not await require_guild_manager(interaction, "cancel all active prompts"):
            return
        count = bot._active_requests.cancel_all()
        await respond(interaction, f"Cancelling `{count}` active prompt(s)." if count else "No active prompts to cancel.")

    @command(name="reset", description="Hard reset runtime state for the bot.", guild=guild)
    @app_commands.guild_only()
    async def reset(interaction: discord.Interaction) -> None:
        if not await require_guild_manager(interaction, "reset bot runtime state"):
            return
        count = bot._active_requests.cancel_all()
        for _option, attr, _label, _toggle in OVERLAY_TOGGLES:
            getattr(bot, attr).clear()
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
