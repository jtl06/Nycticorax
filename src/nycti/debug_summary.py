from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from nycti.discord.logs import usage_logs_report

if TYPE_CHECKING:
    from nycti.config import Settings
    from nycti.db.session import Database

DAILY_LOG_SUMMARY_CHECK_SECONDS = 3600
DAILY_LOG_SUMMARY_MIN_INTERVAL_SECONDS = 86400
DAILY_LOG_SUMMARY_STATE_KEY = "daily_log_summary_posted_at"


async def build_daily_logs_summary(database: Database, *, guild_id: int | None, now: datetime | None = None) -> str:
    current_now = now or datetime.now(timezone.utc)
    report = await usage_logs_report(database, since=current_now - timedelta(hours=24), guild_id=guild_id,
                                     window_label="last 24h", now=current_now)
    return f"nycti_daily_logs_summary\n{report}"


async def post_daily_logs_summary_if_due(bot: Any, *, database: Database, settings: Settings) -> None:
    from nycti.db.models import AppState
    from nycti.error_debug import send_error_debug_message

    if settings.error_debug_channel_id is None:
        return
    now = datetime.now(timezone.utc)
    async with database.session() as session:
        state = await session.get(AppState, DAILY_LOG_SUMMARY_STATE_KEY)
        if _posted_recently(state.value if state is not None else None, now=now):
            return
    summary = await build_daily_logs_summary(database, guild_id=settings.discord_guild_id, now=now)
    if not await send_error_debug_message(bot, channel_id=settings.error_debug_channel_id, content=summary):
        return
    async with database.session() as session:
        if (state := await session.get(AppState, DAILY_LOG_SUMMARY_STATE_KEY)) is None:
            session.add(AppState(key=DAILY_LOG_SUMMARY_STATE_KEY, value=now.isoformat()))
        else:
            state.value = now.isoformat()
        await session.commit()


def _posted_recently(value: str | None, *, now: datetime) -> bool:
    try:
        posted_at = datetime.fromisoformat(value or "")
    except ValueError:
        return False
    if posted_at.tzinfo is None:
        posted_at = posted_at.replace(tzinfo=timezone.utc)
    return (now - posted_at.astimezone(timezone.utc)).total_seconds() < DAILY_LOG_SUMMARY_MIN_INTERVAL_SECONDS
