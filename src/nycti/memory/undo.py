"""Ephemeral reversal of a committed chat edit. Never part of a model or diagnostic payload."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import time
from typing import TYPE_CHECKING, Literal

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import UserSettings

if TYPE_CHECKING:
    from nycti.chat.tool_io import RequestScope
    from nycti.db.session import Database

UNDO_SECONDS = 120
Setting = Literal["personal_profile_md", "market_watchlist"]


@dataclass(frozen=True, slots=True, repr=False)
class SettingsUndo:
    user_id: int
    guild_id: int
    channel_id: int
    version: datetime
    previous: dict[Setting, object]
    expires: float

    @classmethod
    async def before(cls, session: AsyncSession, scope: RequestScope, name: Setting) -> SettingsUndo | None:
        if scope.isolated is not None or not scope.guild_id or not scope.channel_id:
            return None
        row = (await session.execute(
            select(UserSettings.updated_at, getattr(UserSettings, name)).where(
                UserSettings.user_id == scope.user_id, UserSettings.memory_enabled.is_(True),
            )
        )).one_or_none()
        if not row:
            return None
        version, value = row
        previous = {name: value}
        # Several sequential settings writes in one turn share a single undo, unless an
        # unrelated writer intervened. The earliest value wins for repeated edits.
        prior = scope.writes.undo
        if prior and prior.version == version and prior.owner(scope.user_id, scope.guild_id, scope.channel_id):
            previous.update(prior.previous)
        return cls(scope.user_id, scope.guild_id, scope.channel_id, version, previous, 0)

    def owner(self, user_id: int, guild_id: int | None, channel_id: int | None) -> bool:
        return (user_id, guild_id, channel_id) == (self.user_id, self.guild_id, self.channel_id)

    async def after(self, session: AsyncSession, prior: SettingsUndo | None) -> SettingsUndo | None:
        version = await session.scalar(select(UserSettings.updated_at).where(UserSettings.user_id == self.user_id))
        if not version or version == self.version:
            return prior
        return SettingsUndo(self.user_id, self.guild_id, self.channel_id, version, self.previous,
                            time.monotonic() + UNDO_SECONDS)

    async def restore(self, database: Database, *, user_id: int, guild_id: int | None, channel_id: int | None) -> str:
        if not self.owner(user_id, guild_id, channel_id):
            return "Only the member who made this change can undo it here."
        async with database.session() as session:
            if time.monotonic() >= self.expires:
                return "That undo expired."
            restored = await session.scalar(
                update(UserSettings).where(
                    UserSettings.user_id == self.user_id, UserSettings.memory_enabled.is_(True),
                    UserSettings.updated_at == self.version,
                ).values(**self.previous).returning(UserSettings.id)
            )
            if restored is None:
                return "Settings changed or memory was disabled. Nothing was undone."
            await session.commit()
        return "Undid your saved changes."
