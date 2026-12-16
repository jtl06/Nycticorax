"""Discord access and time-window selection for the shared usage report."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import discord
from discord import app_commands

from nycti.discord.common import require_guild
from nycti.usage import usage_logs_report


def _resolve_window(*, period: str, hours: int | None, now: datetime) -> tuple[datetime, str]:
    if period == "week":
        return now - timedelta(days=7), "last 7d"
    window_hours = (hours or 24) if period == "custom" else 24
    return now - timedelta(hours=window_hours), f"last {window_hours}h"


def register_logs_command(bot: Any, *, guild: Any = None) -> None:
    @bot.tree.command(name="logs", description="Show recent model/token/tool usage logs.", guild=guild)
    @app_commands.guild_only()
    @app_commands.describe(
        period="Window preset: day, week, or custom",
        hours="Used only when period is `custom` (1-720)",
    )
    @app_commands.choices(period=[app_commands.Choice(name=name, value=name) for name in ("day", "week", "custom")])
    async def logs_command(
        interaction: discord.Interaction,
        period: str = "day",
        hours: app_commands.Range[int, 1, 720] | None = None,
    ) -> None:
        guild = await require_guild(interaction, manage="view logs")
        if guild is None:
            return
        now = datetime.now(timezone.utc)
        since, window_label = _resolve_window(period=period, hours=hours, now=now)
        report = await usage_logs_report(bot.database, since=since, guild_id=guild.id,
                                         window_label=window_label, now=now)
        await interaction.response.send_message(report, ephemeral=True)
