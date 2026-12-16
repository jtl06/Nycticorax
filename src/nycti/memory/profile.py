from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from nycti.db.models import UserSettings
from nycti.memory.filtering import contains_sensitive_pattern
from nycti.timezones import DEFAULT_TIMEZONE_NAME, resolve_timezone_name


MENTION_MARKER_RE = re.compile(
    r"(?:\buser_id=\d+\b|<@!?\d+>|@[A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
MAX_PROFILE_CHARS = 1_600
# Compose fresh opt-in checks, never a cached list of members.
ENABLED_USERS = select(UserSettings.user_id).where(UserSettings.memory_enabled.is_(True)).correlate(None)


def _normalized_lines(text: str) -> list[str]:
    """Non-empty lines with internal whitespace collapsed."""
    return [line for line in (" ".join(raw.split()) for raw in text.splitlines()) if line]


def clean_profile_markdown(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
        if cleaned.lower().startswith("markdown"):
            cleaned = cleaned[8:].strip()
    return "\n".join(_normalized_lines(cleaned))[:MAX_PROFILE_CHARS]


def strip_noncaller_profile_lines(profile_md: str) -> str:
    return "\n".join(line for line in _normalized_lines(profile_md) if not MENTION_MARKER_RE.search(line))


def strip_sensitive_profile_lines(profile_md: str) -> str:
    return "\n".join(
        line for line in profile_md.splitlines() if line.strip() and not contains_sensitive_pattern(line)
    )


@dataclass(frozen=True, slots=True)
class MemoryPromptSettings:
    user_id: int
    timezone_name: str
    memory_enabled: bool
    personal_profile_md: str
    market_watchlist: tuple[str, ...] | None


class MemoryPreferences:
    """Caller-owned settings. Authorization reads never create a settings row."""

    async def _user_settings(self, session: AsyncSession, user_id: int) -> UserSettings:
        stmt = select(UserSettings).where(UserSettings.user_id == user_id).execution_options(populate_existing=True)
        settings = await session.scalar(stmt)
        if settings is None:
            settings = UserSettings(user_id=user_id, memory_enabled=False, timezone_name=DEFAULT_TIMEZONE_NAME)
            session.add(settings)
            await session.flush()
        return settings

    @staticmethod
    async def is_enabled(session: AsyncSession, user_id: int) -> bool:
        return await session.scalar(ENABLED_USERS.where(UserSettings.user_id == user_id)) is not None

    async def get_enabled_user_ids(
        self, session: AsyncSession, *, user_ids: Iterable[int] | None,
    ) -> tuple[int, ...]:
        stmt = ENABLED_USERS
        if user_ids is not None:
            wanted = tuple(dict.fromkeys(user_ids))
            if not wanted:
                return ()
            stmt = stmt.where(UserSettings.user_id.in_(wanted))
        return tuple(await session.scalars(stmt))

    async def set_enabled(self, session: AsyncSession, user_id: int, enabled: bool) -> bool:
        settings = await self._user_settings(session, user_id)
        settings.memory_enabled = enabled
        await session.flush()
        return settings.memory_enabled

    async def get_prompt_settings(self, session: AsyncSession, user_id: int) -> MemoryPromptSettings:
        """Load prompt-facing user settings with one database lookup."""
        settings = await self._user_settings(session, user_id)
        watchlist = settings.market_watchlist
        return MemoryPromptSettings(
            user_id=user_id, market_watchlist=tuple(watchlist) if watchlist is not None else None,
            timezone_name=resolve_timezone_name(settings.timezone_name),
            memory_enabled=settings.memory_enabled,
            personal_profile_md=settings.personal_profile_md.strip(),
        )

    async def get_timezone_name(self, session: AsyncSession, user_id: int) -> str:
        return (await self.get_prompt_settings(session, user_id)).timezone_name

    async def set_timezone_name(self, session: AsyncSession, user_id: int, timezone_name: str) -> str:
        settings = await self._user_settings(session, user_id)
        settings.timezone_name = resolve_timezone_name(timezone_name)
        await session.flush()
        return settings.timezone_name

    async def get_personal_profile_md(self, session: AsyncSession, user_id: int) -> str:
        return (await self.get_prompt_settings(session, user_id)).personal_profile_md

    async def apply_personal_profile_update(
        self, session: AsyncSession, *, user_id: int, profile_md: str, expected_profile: str | None = None,
    ) -> bool:
        """Persist an explicit profile edit after opt-in and optimistic-state checks."""
        settings = await self._user_settings(session, user_id)
        if not settings.memory_enabled or (
            expected_profile is not None and settings.personal_profile_md.strip() != expected_profile.strip()
        ):
            return False
        cleaned = strip_sensitive_profile_lines(strip_noncaller_profile_lines(clean_profile_markdown(profile_md)))
        if not cleaned:
            return False
        settings.personal_profile_md = cleaned
        await session.flush()
        return True

    async def clear_personal_profile(self, session: AsyncSession, user_id: int) -> bool:
        settings = await self._user_settings(session, user_id)
        had_profile = bool(settings.personal_profile_md.strip())
        settings.personal_profile_md = ""
        await session.flush()
        return had_profile

    async def _prompt_settings_for(
        self, session: AsyncSession, user_id: int, settings: MemoryPromptSettings | None,
    ) -> MemoryPromptSettings | None:
        """Reject mismatched or disabled snapshots. The read itself must enforce current opt-in."""
        current = settings or await self.get_prompt_settings(session, user_id)
        return current if current.user_id == user_id and current.memory_enabled else None
