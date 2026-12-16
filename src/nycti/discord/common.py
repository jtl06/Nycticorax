from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Concatenate, ParamSpec, TypeVar

import discord

from nycti.discord.rate_limits import try_discord_request

P = ParamSpec("P")
T = TypeVar("T")

SERVER_ONLY_MESSAGE = "This command only works in a server channel."
CONFIGURED_GUILD_ONLY_MESSAGE = "This bot is configured for a different server."


def is_configured_guild(*, guild_id: int | None, configured_guild_id: int | None) -> bool:
    return configured_guild_id is None or guild_id == configured_guild_id


def can_manage_guild(user: "discord.abc.User | discord.Member | None") -> bool:
    if not isinstance(user, discord.Member):
        return False
    return bool(user.guild_permissions.manage_guild)


async def respond(interaction: discord.Interaction, content: str) -> bool:
    """Send one ephemeral command reply unless Discord's outbound cooldown is active."""
    return await try_discord_request(
        lambda: interaction.response.send_message(content, ephemeral=True),
    )


async def require_user(interaction: discord.Interaction) -> bool:
    if interaction.user is not None:
        return True
    await respond(interaction, SERVER_ONLY_MESSAGE)
    return False


async def in_transaction(
    bot: Any, operation: Callable[Concatenate[Any, P], Awaitable[T]], *args: P.args, **kwargs: P.kwargs,
) -> T:
    """Run one command write in a short-lived session and commit it."""
    async with bot.database.session() as session:
        result = await operation(session, *args, **kwargs)
        await session.commit()
    return result


async def read_session(
    bot: Any, operation: Callable[Concatenate[Any, P], Awaitable[T]], *args: P.args, **kwargs: P.kwargs,
) -> T:
    async with bot.database.session() as session:
        return await operation(session, *args, **kwargs)


async def require_guild(interaction: discord.Interaction, *, manage: str | None = None) -> discord.Guild | None:
    """Return the authorized guild; a denial always ends the command here."""
    guild = interaction.guild
    if interaction.user is None or guild is None:
        await respond(interaction, SERVER_ONLY_MESSAGE)
    elif manage is not None and not can_manage_guild(interaction.user):
        await respond(interaction, f"You need `Manage Server` permission to {manage}.")
    else:
        return guild
    return None
